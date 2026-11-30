"""Local, least-privilege Home Assistant WebSocket adapter for diyHue.

Only explicitly included light entities are visible or controllable. The
Supervisor credential stays in the add-on; the separate local adapter key is
never returned by an MCP tool or persisted in the MCP audit.
"""
from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import time
from pathlib import Path
from typing import Any

import httpx2
import yaml
from starlette.websockets import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

ADDON = "c863ef44_diyhue"
CORE = "http://supervisor/core/api"
SUPERVISOR = "http://supervisor"
CONFIG = Path("/homeassistant/diyhue/config.yaml")
LIGHTS = CONFIG.with_name("lights.yaml")
CERT = CONFIG.with_name("cert.pem")
KEY = Path("/data/diyhue_adapter_key")
OPTIONS = Path("/data/options.json")
BACKUPS = Path("/data/diyhue_backups")
PROXY_PORT = int(os.environ.get("UNIFIED_MCP_PORT", "8765"))
SERVICE_FIELDS = frozenset({
    "brightness", "color_temp_kelvin", "xy_color", "hs_color",
    "flash", "transition",
})
LOCK = asyncio.Lock()


def included(state: Any) -> bool:
    return (
        isinstance(state, dict)
        and isinstance(state.get("entity_id"), str)
        and state["entity_id"].startswith("light.")
        and isinstance(state.get("attributes"), dict)
        and state["attributes"].get("diyhue") == "include"
    )


def writes_allowed() -> bool:
    opts = json.loads(OPTIONS.read_text())
    return opts.get("write_enabled") is True and opts.get("allow_service_calls") is True


def local_key() -> str:
    if not KEY.is_file():
        return ""
    return KEY.read_text().strip()


def atomic_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def client() -> httpx2.AsyncClient:
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise RuntimeError("Supervisor authentication unavailable")
    return httpx2.AsyncClient(
        headers={"Authorization": "Bearer " + token}, timeout=20.0,
        follow_redirects=False,
    )


async def supervisor(http, method, suffix, payload=None):
    kwargs = {} if payload is None else {"json": payload}
    response = await http.request(method, SUPERVISOR + "/addons/" + ADDON + suffix, timeout=120.0, **kwargs)
    response.raise_for_status()
    body = response.json()
    if body.get("result") != "ok":
        raise RuntimeError("Supervisor rejected diyHue operation")
    return body.get("data", {})


async def visible_states(http):
    response = await http.get(CORE + "/states")
    response.raise_for_status()
    return {s["entity_id"]: s for s in response.json() if included(s)}


def light_command(msg):
    if msg.get("domain") != "light" or msg.get("service") not in ("turn_on", "turn_off"):
        raise ValueError("Only light turn_on/turn_off is supported")
    data = msg.get("service_data")
    if not isinstance(data, dict) or not isinstance(data.get("entity_id"), str):
        raise ValueError("Exactly one light entity_id is required")
    entity_id = data["entity_id"]
    if not re.fullmatch(r"light\.[a-z0-9_]+", entity_id):
        raise ValueError("Invalid light entity_id")
    if set(data) - SERVICE_FIELDS - {"entity_id"}:
        raise ValueError("Unsupported service parameters")
    if set(msg) - {"id", "type", "domain", "service", "service_data"}:
        raise ValueError("Unsupported command parameters")
    return entity_id, msg["service"], data


async def diyhue_websocket(ws: WebSocket):
    # Both add-ons use host networking. Never serve this API over the LAN.
    if ws.client is None or ws.client.host not in ("127.0.0.1", "::1"):
        await ws.close(code=1008)
        return
    key = local_key()
    if not key:
        await ws.close(code=1008)
        return
    await ws.accept()
    send_lock = asyncio.Lock()

    async def send(msg):
        async with send_lock:
            await ws.send_json(msg)

    async def result(mid, value=None, error=None):
        msg = {"id": mid, "type": "result", "success": error is None}
        if error is None:
            msg["result"] = value
        else:
            msg["error"] = {"code": "not_allowed", "message": error}
        await send(msg)

    subscription = None
    try:
        await send({"type": "auth_required", "ha_version": "2026.11.0"})
        auth = await asyncio.wait_for(ws.receive_json(), timeout=10)
        if not isinstance(auth, dict) or auth.get("type") != "auth" or not isinstance(auth.get("access_token"), str) or not hmac.compare_digest(auth["access_token"], key):
            await send({"type": "auth_invalid", "message": "Invalid adapter key"})
            await ws.close(code=1008)
            return
        async with client() as http:
            await send({"type": "auth_ok", "ha_version": "2026.11.0"})

            async def subscribe(mid):
                # Use the official Supervisor WebSocket proxy rather than polling
                # thousands of HA entities on a small Home Assistant host.
                try:
                    async with connect("ws://supervisor/core/websocket", open_timeout=10, max_size=16 * 1024 * 1024) as upstream:
                        challenge = json.loads(await asyncio.wait_for(upstream.recv(), 10))
                        if challenge.get("type") != "auth_required":
                            raise RuntimeError("Unexpected HA handshake")
                        await upstream.send(json.dumps({"type": "auth", "access_token": os.environ["SUPERVISOR_TOKEN"]}))
                        auth_result = json.loads(await asyncio.wait_for(upstream.recv(), 10))
                        if auth_result.get("type") != "auth_ok":
                            raise RuntimeError("HA authentication rejected")
                        await upstream.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
                        ack = json.loads(await asyncio.wait_for(upstream.recv(), 10))
                        if ack.get("type") != "result" or ack.get("id") != 1 or ack.get("success") is not True:
                            raise RuntimeError("HA subscription rejected")
                        await result(mid)
                        async for raw in upstream:
                            event = json.loads(raw)
                            if event.get("type") != "event" or event.get("id") != 1:
                                continue
                            payload = event.get("event", {})
                            if payload.get("event_type") != "state_changed":
                                continue
                            data = payload.get("data", {})
                            state, old = data.get("new_state"), data.get("old_state")
                            if included(state):
                                # Never pass an old state of an unexposed entity.
                                clean = dict(data, old_state=old if included(old) else None)
                            elif included(old):
                                # Notify diyHue that a removed or no-longer-exposed
                                # light is unavailable, without passing its new data.
                                clean = {"entity_id": old["entity_id"], "old_state": old,
                                         "new_state": dict(old, state="unavailable")}
                            else:
                                continue
                            await send({"id": mid, "type": "event",
                                        "event": dict(payload, data=clean)})
                except (WebSocketException, asyncio.TimeoutError, OSError, RuntimeError, ValueError):
                    try:
                        await ws.close(code=1011)
                    except (RuntimeError, WebSocketDisconnect):
                        pass

            while True:
                msg = await ws.receive_json()
                if not isinstance(msg, dict) or type(msg.get("id")) is not int:
                    await ws.close(code=1008)
                    break
                mid, kind = msg["id"], msg.get("type")
                try:
                    if kind == "get_states":
                        await result(mid, list((await visible_states(http)).values()))
                    elif kind == "subscribe_events" and msg.get("event_type") == "state_changed" and subscription is None:
                        subscription = asyncio.create_task(subscribe(mid))
                    elif kind == "ping":
                        await send({"id": mid, "type": "pong"})
                    elif kind == "call_service":
                        if not writes_allowed():
                            raise ValueError("Service calls disabled")
                        entity_id, service, data = light_command(msg)
                        response = await http.get(CORE + "/states/" + entity_id)
                        response.raise_for_status()
                        if not included(response.json()):
                            raise ValueError("Light is not explicitly exposed")
                        response = await http.post(CORE + "/services/light/" + service, json=data)
                        response.raise_for_status()
                        await result(mid, {"context": {}})
                    else:
                        raise ValueError("Unsupported WebSocket command")
                except (ValueError, httpx2.HTTPError):
                    await result(mid, error="Command rejected or Home Assistant unavailable")
    except (WebSocketDisconnect, asyncio.TimeoutError, httpx2.HTTPError, RuntimeError, ValueError):
        pass
    finally:
        if subscription is not None:
            subscription.cancel()
            await asyncio.gather(subscription, return_exceptions=True)


def read_config():
    if CONFIG.is_symlink() or CONFIG.parent.is_symlink():
        raise RuntimeError("Unexpected symlink in diyHue configuration")
    data = yaml.safe_load(CONFIG.read_text())
    if not isinstance(data, dict) or not isinstance(data.get("homeassistant"), dict):
        raise RuntimeError("Unexpected diyHue configuration format")
    return data


async def status():
    async with client() as http:
        info = await supervisor(http, "GET", "/info")
        options = info.get("options", {})
        exposed = list((await visible_states(http)).keys())
        data = read_config()
        ha = data["homeassistant"]
        return {
            "addon_state": info.get("state"),
            "addon_version": info.get("version"),
            "options_accessible": bool(options),
            "adapter_key_present": bool(local_key()),
            "adapter_configured": bool(local_key()) and ha.get("homeAssistantToken") == local_key()
                and ha.get("homeAssistantIp") == "127.0.0.1"
                and ha.get("homeAssistantPort") == PROXY_PORT and ha.get("enabled") is True,
            "included_lights": exposed,
            "automatic_import": ha.get("homeAssistantIncludeByDefault"),
            "certificate_present": CONFIG.with_name("cert.pem").is_file() and CONFIG.with_name("cert.pem").stat().st_size > 0,
        }


async def configure(mac: str, ip: str):
    # This action is limited to the official diyHue add-on and fixed config files.
    if not writes_allowed():
        raise RuntimeError("Writes or service calls are disabled")
    if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", mac):
        raise ValueError("Invalid MAC address")
    octets = bytes.fromhex(mac.replace(":", ""))
    if not any(octets) or octets[0] & 1:
        raise ValueError("MAC must be unicast")
    address = ipaddress.IPv4Address(ip)
    if not address.is_private or address.is_loopback or address.is_link_local:
        raise ValueError("Expected a private LAN IPv4 address")
    with socket.socket() as probe:
        probe.bind((str(address), 0))
    async with LOCK, client() as http:
        info = await supervisor(http, "GET", "/info")
        if info.get("slug") != ADDON or info.get("name") != "diyHue":
            raise RuntimeError("Official diyHue add-on not identified")
        opts = info.get("options")
        if not isinstance(opts, dict) or opts.get("config_path") != "/config/diyhue":
            raise RuntimeError("diyHue options inaccessible or nonstandard config path")
        if info.get("state") not in ("started", "stopped"):
            raise RuntimeError("diyHue is not in a stable state")
        if not await visible_states(http):
            raise RuntimeError("No explicitly exposed Home Assistant light found")
        data = read_config()
        ha = data["homeassistant"]
        key = local_key()
        if ha.get("homeAssistantToken") and ha.get("homeAssistantToken") != key:
            raise RuntimeError("Existing independent diyHue authentication preserved")
        if LIGHTS.is_symlink() or CERT.is_symlink():
            raise RuntimeError("Unexpected symlink in diyHue data")
        existing = yaml.safe_load(LIGHTS.read_text()) if LIGHTS.is_file() else {}
        if existing and not (key and ha.get("homeAssistantToken") == key):
            raise RuntimeError("Existing diyHue installation preserved; manual migration needed")
        newopts = dict(opts, mac=mac.upper(), ip=str(address),
                       no_serve_https=False, http_port=80, https_port=443)
        previous = CONFIG.read_bytes()
        previous_mode = CONFIG.stat().st_mode & 0o777
        BACKUPS.mkdir(mode=0o700, exist_ok=True)
        backup = BACKUPS / ("config-" + str(time.time_ns()) + ".yaml")
        atomic_write(backup, previous)
        if not key:
            key = secrets.token_urlsafe(32)
            atomic_write(KEY, (key + "\n").encode())
        was_running = info["state"] == "started"
        changed_options = False
        changed_config = False
        stopped = False
        removed_empty_cert = False
        try:
            if was_running:
                await supervisor(http, "POST", "/stop", {})
                stopped = True
            # Do not steal HTTP(S) ports from another installed service.
            for port in (80, 443):
                with socket.socket() as probe:
                    probe.bind(("0.0.0.0", port))
            await supervisor(http, "POST", "/options", {"options": newopts})
            changed_options = True
            ha.update(enabled=True, homeAssistantIp="127.0.0.1", homeAssistantPort=PROXY_PORT,
                      homeAssistantToken=key, homeAssistantIncludeByDefault=False,
                      homeAssistantUseHttps=False)
            # Prevent initial discovery of unrelated LAN devices.
            for name in ("yeelight", "native_multi", "tasmota", "wled", "hue_bl",
                         "shelly", "esphome", "hyperion", "tpkasa", "elgato", "govee",
                         "mqtt", "deconz", "port"):
                if isinstance(data.get(name), dict):
                    data[name]["enabled"] = False
            data["discovery"] = True
            atomic_write(CONFIG, yaml.safe_dump(data, sort_keys=False, allow_unicode=True).encode())
            changed_config = True
            # diyHue 2.0.46 generates a certificate only if the file is absent.
            # A zero-length file is not a certificate and blocks this initialisation.
            if CERT.is_file() and CERT.stat().st_size == 0:
                CERT.unlink()
                removed_empty_cert = True
            await supervisor(http, "POST", "/start", {})
        except Exception:
            # Restore prior settings if the transaction fails before completion.
            # A timed-out start can still have succeeded. Stop the scoped app
            # before restoring its files; do not overwrite a running config.
            current = await supervisor(http, "GET", "/info")
            if current.get("state") == "started" and (changed_config or changed_options):
                await supervisor(http, "POST", "/stop", {})
            if changed_config:
                atomic_write(CONFIG, previous, previous_mode)
            if removed_empty_cert and not CERT.exists():
                atomic_write(CERT, b"")
            if changed_options:
                await supervisor(http, "POST", "/options", {"options": opts})
            if stopped:
                await supervisor(http, "POST", "/start", {})
            raise
        return {"configured": True, "addon_start_accepted": True,
                "included_lights": list((await visible_states(http)).keys()),
                "next": "Verify certificate, discovery and actual Hue app pairing."}
