"""A set counts as done only when Zigbee2MQTT confirms it, except for sleepy battery devices."""

import asyncio
import json

import zigbee2mqtt_shared.service as svc
from zigbee2mqtt_shared.service import NO_ANSWER, Zigbee2MqttService

CANOPY = {"ieee_address": "0x348d13fffe576a95", "friendly_name": "0x348d13fffe576a95", "power_source": "Mains (single phase)"}
SENSOR = {"ieee_address": "0xa4c1381f1fecffff", "friendly_name": "Hall Sensor", "power_source": "Battery"}


class _FakeWS:
    """Zigbee2MQTT on connect sends bridge/devices; a set is answered with ``reply`` (or nothing)."""

    def __init__(self, reply):
        self._queue = asyncio.Queue()
        self._queue.put_nowait(json.dumps({"topic": "bridge/devices", "payload": [CANOPY, SENSOR]}))
        self._reply = reply

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, raw):
        if self._reply is not None:
            self._queue.put_nowait(json.dumps(self._reply(json.loads(raw)["topic"][: -len("/set")])))

    async def recv(self):
        return await self._queue.get()


def _set(monkeypatch, name, reply):
    import websockets

    monkeypatch.setattr(svc, "_CONFIRM_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(svc, "_IDLE_AFTER_DEVICES_SECONDS", 0.05)
    service = Zigbee2MqttService()
    monkeypatch.setattr(service, "_build_url", lambda: "ws://z2m.test:8099/api")
    monkeypatch.setattr(websockets, "connect", lambda *a, **k: _FakeWS(reply))
    return asyncio.run(service.publish_set(name, {"state": "ON"}))


def test_a_confirmed_set_succeeds(monkeypatch):
    assert _set(monkeypatch, CANOPY["friendly_name"], lambda n: {"topic": n, "payload": {"state": "ON"}}) == (True, None)


def test_a_mains_device_that_never_answers_fails(monkeypatch):
    # The office canopy on 2026-12-10: NWK_NO_ROUTE, logged by Zigbee2MQTT ~20 s later.
    assert _set(monkeypatch, CANOPY["friendly_name"], None) == (False, NO_ANSWER)


def test_a_sleepy_battery_device_is_not_a_failure(monkeypatch):
    assert _set(monkeypatch, SENSOR["friendly_name"], None) == (True, None)


def test_an_error_logged_in_time_is_still_reported(monkeypatch):
    err = lambda n: {"topic": "bridge/logging", "payload": {"level": "error", "message": f"Publish 'set' to '{n}' failed"}}
    ok, msg = _set(monkeypatch, CANOPY["friendly_name"], err)
    assert not ok and "failed" in msg
