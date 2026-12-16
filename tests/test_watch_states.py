"""watch_states (SDK 0.32.0) names each Jarvis device whose state Zigbee2MQTT changes, and only those."""

import asyncio
import json

import zigbee2mqtt_shared.service as svc
from device_families.zigbee2mqtt import protocol as proto
from zigbee2mqtt_shared.service import Zigbee2MqttService, entity_id_for

# A light + fan canopy (as in test_fans): two Jarvis devices.
CANOPY = {"ieee_address": "0x00000000000000aa", "friendly_name": "Bedroom", "type": "Router", "supported": True,
          "definition": {"vendor": "Inovelli", "model": "VZM36", "exposes": [
              {"type": "light", "features": [{"property": "state"}, {"property": "brightness", "value_max": 254}]},
              {"type": "fan", "features": [{"property": "fan_state", "type": "binary"}]}]}}
LIGHT = entity_id_for(CANOPY["ieee_address"])
FAN = entity_id_for(CANOPY["ieee_address"], "fan")


class _FakeWS:
    """Plays one connection's messages, then drops it."""

    def __init__(self, messages):
        self._messages = [json.dumps(m) for m in messages]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        if not self._messages:
            raise ConnectionError("dropped")
        return self._messages.pop(0)


def _watch(monkeypatch, connections, want):
    import websockets

    service = Zigbee2MqttService()
    monkeypatch.setattr(service, "_devices", {})
    monkeypatch.setattr(service, "_states", {})
    monkeypatch.setattr(service, "_availability", {})
    monkeypatch.setattr(service, "_build_url", lambda: "ws://z2m.test:8099/api")
    monkeypatch.setattr(svc, "_WATCH_RETRY_SECONDS", 0)
    plays = iter(connections)
    monkeypatch.setattr(websockets, "connect", lambda *a, **k: _FakeWS(next(plays)))

    async def run():
        got = []
        gen = proto.Zigbee2MqttProtocol().watch_states()
        async for entity_id in gen:
            got.append(entity_id)
            if len(got) == want:
                await gen.aclose()
        return got

    return asyncio.run(asyncio.wait_for(run(), 5))


def state(**payload):
    return {"topic": CANOPY["friendly_name"], "payload": payload}


def test_only_what_a_jarvis_device_shows_counts(monkeypatch):
    got = _watch(monkeypatch, [[
        {"topic": "bridge/devices", "payload": [CANOPY]},
        {"topic": "bridge/state", "payload": {"state": "online"}},
        state(state="ON", brightness=254, fan_state="OFF", linkquality=90),  # first sight: both
        state(state="ON", brightness=254, fan_state="OFF", linkquality=72),  # link quality only
        state(state="OFF", brightness=254, fan_state="OFF", linkquality=72),  # the light
        {"topic": "Bedroom/set", "payload": {"fan_state": "ON"}},  # Jarvis's own command
        state(state="OFF", brightness=254, fan_state="ON", linkquality=72),  # the fan
        {"topic": "Bedroom/availability", "payload": {"state": "offline"}},  # both go offline
    ]], want=6)
    assert got == [LIGHT, FAN, LIGHT, FAN, LIGHT, FAN]


def test_it_reconnects_after_a_drop(monkeypatch):
    first = [{"topic": "bridge/devices", "payload": [CANOPY]}, state(state="ON", fan_state="OFF")]
    second = [{"topic": "bridge/devices", "payload": [CANOPY]}, state(state="OFF", fan_state="OFF")]
    assert _watch(monkeypatch, [first, second], want=3) == [LIGHT, FAN, LIGHT]


def test_it_waits_for_a_url_instead_of_ending(monkeypatch):
    service = Zigbee2MqttService()
    monkeypatch.setattr(service, "_build_url", lambda: None)
    monkeypatch.setattr(svc, "_WATCH_UNCONFIGURED_SECONDS", 0.01)

    async def run():
        gen = service.watch_states()
        try:
            await asyncio.wait_for(gen.__anext__(), 0.1)
        except asyncio.TimeoutError:
            return "still waiting"
        return "ended or yielded"

    assert asyncio.run(run()) == "still waiting"
