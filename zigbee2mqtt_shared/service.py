"""Zigbee2MQTT service: singleton WebSocket client for device data and control.

Talks to the Zigbee2MQTT frontend WebSocket (default ws://host:8080/api).
On connect Zigbee2MQTT streams ``bridge/devices`` plus every device's last
known state and availability. Control is a ``{"topic": "<name>/set",
"payload": {...}}`` message on the same socket.

The cache is refreshed by the Zigbee2MQTT agent on a timer and on demand.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Iterator, Optional
from urllib.parse import urlencode, urlsplit, urlunsplit

try:
    from jarvis_log_client import JarvisLogger
except ImportError:
    import logging

    class JarvisLogger:
        def __init__(self, **kw: Any) -> None:
            self._log = logging.getLogger(kw.get("service", __name__))

        def info(self, msg: str, **kw: Any) -> None:
            self._log.info(msg)

        def warning(self, msg: str, **kw: Any) -> None:
            self._log.warning(msg)

        def error(self, msg: str, **kw: Any) -> None:
            self._log.error(msg)

        def debug(self, msg: str, **kw: Any) -> None:
            self._log.debug(msg)


from jarvis_command_sdk import JarvisStorage

logger = JarvisLogger(service="device.zigbee2mqtt")

_storage: JarvisStorage = JarvisStorage("zigbee2mqtt")

ENTITY_PREFIX: str = "zigbee_"

_DEFAULT_MAX_AGE_SECONDS: int = 300
_FETCH_TIMEOUT_SECONDS: float = 15.0
_IDLE_AFTER_DEVICES_SECONDS: float = 0.8
# Zigbee2MQTT publishes the device's state once the device acknowledges a set (well under a
# second on a healthy mesh); an unreachable device errors only after ~20 s of retries.
_CONFIRM_WAIT_SECONDS: float = 5.0
NO_ANSWER: str = "The device didn't answer. It may have lost power or be out of range of the Zigbee network."
_MAX_WS_SIZE: int = 10_000_000
# watch_states: the first retry after a drop (doubling to the max), and how often an
# unconfigured URL is looked at again.
_WATCH_RETRY_SECONDS: float = 5.0
_WATCH_RETRY_MAX_SECONDS: float = 300.0
_WATCH_UNCONFIGURED_SECONDS: float = 60.0

# Zigbee2MQTT top-level expose type -> Jarvis domain
_EXPOSE_TO_DOMAIN: dict[str, str] = {
    "light": "light",
    "switch": "switch",
    "lock": "lock",
    "climate": "climate",
    "cover": "cover",
    "fan": "fan",
}

# First match wins
_DOMAIN_PRIORITY: list[str] = ["lock", "climate", "cover", "light", "switch", "fan"]

# Domains split out as their own Jarvis device when a Zigbee device also has another
# (e.g. Inovelli's VZM36 canopy module: a light and a fan). Its entity id gets "_<domain>".
_SPLIT_DOMAINS: tuple[str, ...] = ("fan",)

_BRIGHTNESS_DEFAULT_MAX: int = 254


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def entity_id_for(ieee: str, sub: str | None = None) -> str:
    """Stable entity id from an IEEE address ('0x00158d...' -> 'zigbee_00158d...'), with
    '_<sub>' for a split-out part of the device ('zigbee_00158d..._fan')."""
    base: str = ENTITY_PREFIX + ieee.lower().replace("0x", "", 1)
    return f"{base}_{sub}" if sub else base


def _entity_tail(entity_id: str) -> str | None:
    # Accept "zigbee_xxx[_sub]" or "<domain>.zigbee_xxx[_sub]"
    tail: str = (entity_id or "").rsplit(".", 1)[-1]
    if not tail.startswith(ENTITY_PREFIX):
        return None
    return tail[len(ENTITY_PREFIX):] or None


def ieee_from_entity_id(entity_id: str) -> str | None:
    """Inverse of entity_id_for."""
    rest: str | None = _entity_tail(entity_id)
    return f"0x{rest.split('_', 1)[0]}" if rest else None


def sub_from_entity_id(entity_id: str) -> str | None:
    """The split-out part an entity id names ('fan'), or None for the device's main part."""
    rest: str | None = _entity_tail(entity_id)
    return rest.split("_", 1)[1] if rest and "_" in rest else None


def iter_exposes(exposes: list[dict[str, Any]] | None) -> Iterator[dict[str, Any]]:
    """Yield every expose entry, recursing into nested ``features``."""
    for expose in exposes or []:
        if not isinstance(expose, dict):
            continue
        yield expose
        features: Any = expose.get("features")
        if isinstance(features, list):
            yield from iter_exposes(features)


def device_exposes(device: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not device:
        return []
    definition: Any = device.get("definition") or {}
    exposes: Any = definition.get("exposes") if isinstance(definition, dict) else None
    return exposes if isinstance(exposes, list) else []


def find_expose(device: dict[str, Any] | None, prop: str) -> dict[str, Any] | None:
    """Find an expose (at any depth) by its ``property`` name."""
    for expose in iter_exposes(device_exposes(device)):
        if expose.get("property") == prop:
            return expose
    return None


def classify_device(device: dict[str, Any]) -> str | None:
    """Determine the main Jarvis domain for a Zigbee2MQTT device, or None to skip it."""
    parts: list[tuple[str, str | None]] = device_parts(device)
    return parts[0][0] if parts else None


def device_parts(device: dict[str, Any]) -> list[tuple[str, str | None]]:
    """The Jarvis devices one Zigbee2MQTT device becomes, as (domain, sub): the main domain
    (sub None) first, then each split-out domain it also has (sub = the domain)."""
    found: list[str] = _found_domains(device)
    if not found:
        return []
    main: str = found[0]
    return [(main, None)] + [(d, d) for d in found[1:] if d in _SPLIT_DOMAINS]


def domain_for_entity(device: dict[str, Any], entity_id: str) -> str | None:
    """The domain an entity id of this device controls."""
    sub: str | None = sub_from_entity_id(entity_id)
    for domain, part in device_parts(device):
        if part == sub:
            return domain
    return None


def _found_domains(device: dict[str, Any]) -> list[str]:
    """The Jarvis domains a device exposes, in _DOMAIN_PRIORITY order."""
    if device.get("type") == "Coordinator" or device.get("disabled") or device.get("supported") is False:
        return []

    found: set[str] = set()
    for expose in device_exposes(device):
        if not isinstance(expose, dict):
            continue
        domain: str | None = _EXPOSE_TO_DOMAIN.get(str(expose.get("type", "")))
        if domain:
            found.add(domain)

    return [d for d in _DOMAIN_PRIORITY if d in found]


def part_name(name: str, domain: str | None) -> str:
    """A part's name when a device has several: 'Living Room' + 'fan' -> 'Living Room Fan'."""
    return f"{name} {domain.title()}" if domain else name


_SPEED_ORDER: tuple[str, ...] = ("low", "medium", "high")


def fan_speeds(device: dict[str, Any] | None) -> list[str]:
    """The speeds a fan can be set to (its fan_mode values but off/on, which the power
    buttons cover), low to high first, then the device's own extras (e.g. 'smart')."""
    expose: dict[str, Any] | None = find_expose(device, "fan_mode")
    values: Any = expose.get("values") if expose else None
    if not isinstance(values, list):
        return []
    named: list[str] = [str(v) for v in values if str(v) not in ("off", "on")]
    return [v for v in _SPEED_ORDER if v in named] + [v for v in named if v not in _SPEED_ORDER]


def brightness_max(device: dict[str, Any] | None) -> int:
    expose: dict[str, Any] | None = find_expose(device, "brightness")
    if expose:
        try:
            value: int = int(expose.get("value_max", _BRIGHTNESS_DEFAULT_MAX))
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    return _BRIGHTNESS_DEFAULT_MAX


def extract_state(
    device: dict[str, Any],
    domain: str,
    raw: dict[str, Any] | None,
    available: bool | None,
) -> dict[str, Any]:
    """Convert a Zigbee2MQTT state payload into Jarvis state fields."""
    raw = raw or {}
    state: dict[str, Any] = {}

    if domain == "switch":
        value: Any = str(raw.get("state", "")).upper()
        if value in ("ON", "OFF"):
            state["state"] = value.lower()

    elif domain == "light":
        value = str(raw.get("state", "")).upper()
        if value in ("ON", "OFF"):
            state["state"] = value.lower()
        brightness: Any = raw.get("brightness")
        if brightness is not None and state.get("state") == "on":
            try:
                state["brightness"] = round(float(brightness) * 100 / brightness_max(device))
            except (TypeError, ValueError):
                pass
        if raw.get("color_temp") is not None:
            state["color_temp"] = raw.get("color_temp")

    elif domain == "fan":
        value = str(raw.get("fan_state", "")).upper()
        if value in ("ON", "OFF"):
            state["state"] = value.lower()
        if raw.get("fan_mode") is not None:
            state["mode"] = raw.get("fan_mode")
        speeds: list[str] = fan_speeds(device)
        if speeds:
            state["modes"] = speeds

    elif domain == "lock":
        lock_state: str = str(raw.get("lock_state", "")).lower()
        simple: str = str(raw.get("state", "")).upper()
        if lock_state in ("locked", "unlocked"):
            state["state"] = lock_state
        elif lock_state:
            state["state"] = lock_state
        elif simple == "LOCK":
            state["state"] = "locked"
        elif simple == "UNLOCK":
            state["state"] = "unlocked"

    elif domain == "climate":
        if raw.get("local_temperature") is not None:
            state["current_temperature"] = raw.get("local_temperature")
        for key in ("occupied_heating_setpoint", "current_heating_setpoint", "occupied_cooling_setpoint"):
            if raw.get(key) is not None:
                state["target_temperature"] = raw.get(key)
                break
        if raw.get("system_mode") is not None:
            state["hvac_mode"] = raw.get("system_mode")
            state["state"] = str(raw.get("system_mode"))
        if raw.get("running_state") is not None:
            state["running_state"] = raw.get("running_state")

    elif domain == "cover":
        position: Any = raw.get("position")
        cover_state: str = str(raw.get("state", "")).upper()
        if position is not None:
            try:
                pos: float = float(position)
                if pos <= 0:
                    state["state"] = "closed"
                else:
                    state["state"] = "open"
                    if pos < 100:
                        state["position"] = pos
            except (TypeError, ValueError):
                pass
        if "state" not in state:
            if cover_state == "OPEN":
                state["state"] = "open"
            elif cover_state == "CLOSE":
                state["state"] = "closed"
            elif cover_state == "STOP":
                state["state"] = "open"

    if raw.get("battery") is not None:
        state["battery"] = raw.get("battery")
    if raw.get("linkquality") is not None:
        state["linkquality"] = raw.get("linkquality")

    if available is False:
        state["state"] = "offline"
    elif "state" not in state:
        state["state"] = "unknown"

    return state


def _summarize(state: dict[str, Any], domain: str) -> str:
    value: str = str(state.get("state", "unknown"))
    if domain == "light" and "brightness" in state:
        return f"on ({state['brightness']}%)"
    if domain == "fan" and value == "on" and state.get("mode"):
        return f"on ({state['mode']})"
    if domain == "cover" and "position" in state:
        return f"open ({round(state['position'])}%)"
    if domain == "climate" and state.get("target_temperature") is not None:
        return f"setpoint {state['target_temperature']}"
    return value


def _parse_message(raw: Any) -> tuple[str, Any] | None:
    try:
        msg: Any = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(msg, dict):
        return None
    topic: Any = msg.get("topic")
    if not isinstance(topic, str):
        return None
    return topic, msg.get("payload")


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class Zigbee2MqttService:
    """Singleton Zigbee2MQTT WebSocket client with a device/state cache."""

    _instance: Optional["Zigbee2MqttService"] = None

    def __new__(cls) -> "Zigbee2MqttService":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return
        self._initialized: bool = True

        self._devices: dict[str, dict[str, Any]] = {}      # ieee -> bridge/devices entry
        self._states: dict[str, dict[str, Any]] = {}       # friendly_name -> state payload
        self._availability: dict[str, bool] = {}           # friendly_name -> online?
        self._last_refresh: datetime | None = None
        self._last_error: str | None = None

    # -- configuration -----------------------------------------------------

    @staticmethod
    def _build_url() -> str | None:
        """Build the WebSocket URL (read secrets fresh; they may be set after init)."""
        raw: str | None = _storage.get_secret("ZIGBEE2MQTT_URL")
        if not raw or not raw.strip():
            return None
        raw = raw.strip()
        if "://" not in raw:
            raw = "ws://" + raw
        parts = urlsplit(raw)
        scheme: str = {"http": "ws", "https": "wss"}.get(parts.scheme, parts.scheme)
        path: str = parts.path
        if path in ("", "/"):
            path = "/api"
        query: str = parts.query
        token: str | None = _storage.get_secret("ZIGBEE2MQTT_AUTH_TOKEN")
        if token and token.strip() and "token=" not in query:
            extra: str = urlencode({"token": token.strip()})
            query = f"{query}&{extra}" if query else extra
        return urlunsplit((scheme, parts.netloc, path, query, ""))

    @staticmethod
    def _host_for_log(url: str) -> str:
        return urlsplit(url).netloc

    # -- refresh -----------------------------------------------------------

    async def refresh_if_stale(self, max_age_seconds: int = _DEFAULT_MAX_AGE_SECONDS) -> None:
        if self._last_refresh is not None:
            age: float = (datetime.now(timezone.utc) - self._last_refresh).total_seconds()
            if age < max_age_seconds:
                return
        await self.fetch_devices()

    async def fetch_devices(self) -> None:
        """Connect, read the initial dump (devices + states) and update the cache."""
        url: str | None = self._build_url()
        if not url:
            self._last_error = "ZIGBEE2MQTT_URL not configured"
            logger.warning("Zigbee2MQTT fetch skipped, no URL configured")
            return

        try:
            import websockets
        except ImportError:
            self._last_error = "websockets package not installed"
            logger.error("websockets package required for Zigbee2MQTT")
            return

        try:
            async with websockets.connect(url, max_size=_MAX_WS_SIZE, close_timeout=5) as ws:
                devices, states, availability = await self._read_dump(ws)
            if devices is None:
                self._last_error = "No device list received from Zigbee2MQTT"
                logger.error(self._last_error, host=self._host_for_log(url))
                return
            self._apply_dump(devices, states, availability)
            logger.info("Zigbee2MQTT devices refreshed", count=len(self._devices))
        except asyncio.TimeoutError:
            self._last_error = "Connection timeout"
            logger.error("Zigbee2MQTT connection timeout", host=self._host_for_log(url))
        except ConnectionRefusedError:
            self._last_error = "Connection refused, is Zigbee2MQTT running?"
            logger.error("Zigbee2MQTT connection refused", host=self._host_for_log(url))
        except Exception as e:
            self._last_error = str(e)
            logger.error("Zigbee2MQTT fetch error", error=str(e), error_type=type(e).__name__)

    @staticmethod
    async def _read_dump(
        ws: Any,
    ) -> tuple[list[dict[str, Any]] | None, dict[str, dict[str, Any]], dict[str, bool]]:
        """Read the initial burst Zigbee2MQTT sends on connect."""
        loop = asyncio.get_running_loop()
        deadline: float = loop.time() + _FETCH_TIMEOUT_SECONDS
        devices: list[dict[str, Any]] | None = None
        states: dict[str, dict[str, Any]] = {}
        availability: dict[str, bool] = {}

        while True:
            remaining: float = deadline - loop.time()
            if remaining <= 0:
                break
            wait: float = remaining if devices is None else min(_IDLE_AFTER_DEVICES_SECONDS, remaining)
            try:
                raw: Any = await asyncio.wait_for(ws.recv(), timeout=wait)
            except asyncio.TimeoutError:
                break

            parsed = _parse_message(raw)
            if parsed is None:
                continue
            topic, payload = parsed

            if topic == "bridge/devices":
                if isinstance(payload, list):
                    devices = [d for d in payload if isinstance(d, dict)]
            elif topic.startswith("bridge/"):
                continue
            elif topic.endswith("/availability"):
                if isinstance(payload, dict):
                    name: str = topic[: -len("/availability")]
                    availability[name] = str(payload.get("state", "")).lower() == "online"
            elif isinstance(payload, dict):
                states[topic] = payload

        return devices, states, availability

    def _apply_dump(
        self,
        devices: list[dict[str, Any]],
        states: dict[str, dict[str, Any]],
        availability: dict[str, bool],
    ) -> None:
        self._devices = {
            str(d["ieee_address"]).lower(): d for d in devices if d.get("ieee_address")
        }
        self._states = states
        self._availability = availability
        self._last_refresh = datetime.now(timezone.utc)
        self._last_error = None

    # -- control -----------------------------------------------------------

    async def publish_set(self, friendly_name: str, payload: dict[str, Any]) -> tuple[bool, str | None]:
        """Send ``<friendly_name>/set`` and wait briefly for confirmation.

        Returns (True, None) on success, (False, message) on failure. Sleepy
        battery devices may not report back; that is still treated as success.
        A mains-powered device that doesn't answer is a failure: Zigbee2MQTT
        only logs its error after ~20 s of retries, long after we stop waiting.
        """
        url: str | None = self._build_url()
        if not url:
            return False, "ZIGBEE2MQTT_URL not configured"

        try:
            import websockets
        except ImportError:
            return False, "websockets package not installed"

        try:
            async with websockets.connect(url, max_size=_MAX_WS_SIZE, close_timeout=5) as ws:
                # Drain the initial dump so stale cached states aren't mistaken for confirmation.
                devices, states, availability = await self._read_dump(ws)
                if devices is not None:
                    self._apply_dump(devices, states, availability)

                await ws.send(json.dumps({"topic": f"{friendly_name}/set", "payload": payload}))

                loop = asyncio.get_running_loop()
                deadline: float = loop.time() + _CONFIRM_WAIT_SECONDS
                while True:
                    remaining: float = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        raw: Any = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    except asyncio.TimeoutError:
                        break
                    parsed = _parse_message(raw)
                    if parsed is None:
                        continue
                    topic, msg_payload = parsed

                    if topic == friendly_name and isinstance(msg_payload, dict):
                        merged: dict[str, Any] = dict(self._states.get(friendly_name, {}))
                        merged.update(msg_payload)
                        self._states[friendly_name] = merged
                        logger.info("Zigbee2MQTT set confirmed", device=friendly_name)
                        return True, None
                    if topic == "bridge/logging" and isinstance(msg_payload, dict):
                        if (
                            str(msg_payload.get("level", "")).lower() == "error"
                            and friendly_name in str(msg_payload.get("message", ""))
                        ):
                            return False, str(msg_payload.get("message"))
            if self._sleepy(friendly_name):
                logger.info("Zigbee2MQTT set sent (battery device, not confirmed)", device=friendly_name)
                return True, None
            logger.warning("Zigbee2MQTT set not confirmed", device=friendly_name)
            return False, NO_ANSWER
        except Exception as e:
            logger.error("Zigbee2MQTT set error", error=str(e), device=friendly_name)
            return False, str(e)

    def _sleepy(self, friendly_name: str) -> bool:
        """A battery device may hold a set until it next wakes, so silence is not a failure."""
        for dev in self._devices.values():
            if friendly_name in (dev.get("friendly_name"), dev.get("ieee_address")):
                return str(dev.get("power_source") or "").lower() == "battery"
        return False

    # -- cache accessors ---------------------------------------------------

    # -- live changes (SDK 0.32.0 watch_states) ----------------------------

    async def watch_states(self) -> AsyncIterator[str]:
        """The entity id of each Jarvis device whose state changes, for as long as it runs.

        One WebSocket held open, reconnecting after a drop with a growing delay. Never returns
        on its own: the node counts a watcher that keeps ending as a failing package, and an
        unconfigured URL is waited out the same way."""
        delay: float = _WATCH_RETRY_SECONDS
        while True:
            url: str | None = self._build_url()
            if not url:
                await asyncio.sleep(_WATCH_UNCONFIGURED_SECONDS)
                continue
            try:
                import websockets

                async with websockets.connect(url, max_size=_MAX_WS_SIZE, close_timeout=5) as ws:
                    logger.info("Zigbee2MQTT watching for changes", host=self._host_for_log(url))
                    delay = _WATCH_RETRY_SECONDS
                    while True:
                        parsed = _parse_message(await ws.recv())
                        if parsed is not None:
                            for entity_id in self._note(*parsed):
                                yield entity_id
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Zigbee2MQTT watch dropped", error=str(e), error_type=type(e).__name__)
            await asyncio.sleep(delay)
            delay = min(delay * 2, _WATCH_RETRY_MAX_SECONDS)

    def _note(self, topic: str, payload: Any) -> list[str]:
        """Apply one message to the cache; the entity ids whose Jarvis state it changed."""
        if topic == "bridge/devices":
            if isinstance(payload, list):
                self._devices = {
                    str(d["ieee_address"]).lower(): d
                    for d in payload if isinstance(d, dict) and d.get("ieee_address")
                }
            return []
        if topic.startswith("bridge/") or topic.endswith(("/set", "/get")):
            return []
        name: str = topic
        before_raw: dict[str, Any] = self._states.get(name, {})
        before_up: bool | None = self._availability.get(name)
        if topic.endswith("/availability"):
            if not isinstance(payload, dict):
                return []
            name = topic[: -len("/availability")]
            before_raw, before_up = self._states.get(name, {}), self._availability.get(name)
            self._availability[name] = str(payload.get("state", "")).lower() == "online"
        elif isinstance(payload, dict):
            self._states[name] = payload
        else:
            return []
        device = next((d for d in self._devices.values() if d.get("friendly_name") == name), None)
        if device is None:
            return []
        ieee: str = str(device["ieee_address"]).lower()
        after_raw, after_up = self._states.get(name, {}), self._availability.get(name)
        # Only what a Jarvis device shows counts: link quality and the like change all the time.
        return [
            entity_id_for(ieee, sub)
            for domain, sub in device_parts(device)
            if extract_state(device, domain, before_raw, before_up) != extract_state(device, domain, after_raw, after_up)
        ]

    def get_device(self, ieee: str) -> dict[str, Any] | None:
        return self._devices.get(ieee.lower())

    def get_all_devices(self) -> dict[str, dict[str, Any]]:
        return self._devices

    def get_device_state(self, friendly_name: str) -> dict[str, Any]:
        return self._states.get(friendly_name, {})

    def is_available(self, friendly_name: str) -> bool | None:
        return self._availability.get(friendly_name)

    def get_context_data(self) -> dict[str, Any]:
        """Cached Zigbee data for voice request context."""
        devices: list[dict[str, Any]] = []
        for ieee, device in self._devices.items():
            name: str = str(device.get("friendly_name") or ieee)
            parts: list[tuple[str, str | None]] = device_parts(device)
            for domain, sub in parts:
                state: dict[str, Any] = extract_state(
                    device, domain, self._states.get(name), self._availability.get(name),
                )
                devices.append({
                    "entity_id": f"{domain}.{entity_id_for(ieee, sub)}",
                    "name": part_name(name, domain if len(parts) > 1 else None),
                    "domain": domain,
                    "state": _summarize(state, domain),
                })

        return {
            "devices": devices,
            "device_count": len(self._devices),
            "last_refresh": self._last_refresh.isoformat() if self._last_refresh else None,
            "last_error": self._last_error,
        }