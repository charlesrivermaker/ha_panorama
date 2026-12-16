"""MQTT discovery bridge: a 'Capture now' button, an Image entity for the latest
panorama, and status/running sensors -- all grouped under one HA device.
"""
from __future__ import annotations

import json
import logging

import paho.mqtt.client as mqtt

log = logging.getLogger("panorama.mqtt")

BASE = "panorama"
DISCOVERY = "homeassistant"
AVAIL = f"{BASE}/available"
CMD = f"{BASE}/capture/set"
IMG = f"{BASE}/image"
STATUS = f"{BASE}/status"
STATUS_ATTR = f"{BASE}/status/attr"
RUNNING = f"{BASE}/running"

DEVICE = {
    "identifiers": ["camera_panorama"],
    "name": "Camera Panorama",
    "manufacturer": "ha-panorama",
    "model": "ONVIF PTZ stitcher",
}


class MqttBridge:
    def __init__(self, settings: dict, on_command):
        self._settings = settings
        self._on_command = on_command
        self._connected = False
        try:
            self._client = mqtt.Client(
                client_id="ha-panorama",
                callback_api_version=mqtt.CallbackAPIVersion.VERSION1,
            )
        except (AttributeError, TypeError):      # paho < 2.0
            self._client = mqtt.Client(client_id="ha-panorama")
        if settings.get("username"):
            self._client.username_pw_set(settings["username"], settings.get("password"))
        if settings.get("ssl"):
            self._client.tls_set()
        self._client.will_set(AVAIL, "offline", retain=True)
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message

    def start(self):
        host, port = self._settings["host"], self._settings["port"]
        log.info("Connecting to MQTT %s:%s", host, port)
        self._client.connect_async(host, port, keepalive=60)
        self._client.loop_start()

    def stop(self):
        try:
            self._client.publish(AVAIL, "offline", retain=True)
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:                        # noqa: BLE001
            pass

    # ----- callbacks --------------------------------------------------
    def _on_connect(self, client, userdata, flags, rc, properties=None):
        if rc != 0:
            log.error("MQTT connect failed rc=%s", rc)
            return
        self._connected = True
        log.info("MQTT connected; publishing discovery")
        client.publish(AVAIL, "online", retain=True)
        client.subscribe(CMD)
        self._publish_discovery()

    def _on_message(self, client, userdata, msg):
        if msg.topic == CMD:
            log.info("MQTT capture command received")
            try:
                self._on_command()
            except Exception as exc:             # noqa: BLE001
                log.warning("command handler error: %s", exc)

    # ----- discovery --------------------------------------------------
    def _cfg(self, component, object_id, payload):
        payload = dict(payload)
        payload["availability_topic"] = AVAIL
        payload["device"] = DEVICE
        topic = f"{DISCOVERY}/{component}/{BASE}/{object_id}/config"
        self._client.publish(topic, json.dumps(payload), retain=True)

    def _publish_discovery(self):
        self._cfg("button", "capture", {
            "name": "Capture now",
            "unique_id": "panorama_capture",
            "command_topic": CMD,
            "payload_press": "PRESS",
            "icon": "mdi:camera-burst",
        })
        self._cfg("image", "latest", {
            "name": "Latest panorama",
            "unique_id": "panorama_latest",
            "image_topic": IMG,
            "content_type": "image/jpeg",
        })
        self._cfg("sensor", "status", {
            "name": "Panorama status",
            "unique_id": "panorama_status",
            "state_topic": STATUS,
            "json_attributes_topic": STATUS_ATTR,
            "icon": "mdi:panorama-variant",
        })
        self._cfg("binary_sensor", "running", {
            "name": "Panorama capturing",
            "unique_id": "panorama_running",
            "state_topic": RUNNING,
            "payload_on": "ON",
            "payload_off": "OFF",
            "device_class": "running",
        })

    # ----- publishing -------------------------------------------------
    def publish_state(self, state: dict):
        if not self._connected:
            return
        self._client.publish(STATUS, str(state.get("last_status", "idle")), retain=True)
        self._client.publish(RUNNING, "ON" if state.get("running") else "OFF", retain=True)
        attrs = {
            "last_run": state.get("last_run"),
            "duration_s": state.get("last_duration_s"),
            "size": state.get("last_size"),
            "file": state.get("last_file"),
            "error": state.get("last_error"),
        }
        self._client.publish(STATUS_ATTR, json.dumps(attrs), retain=True)

    def publish_image(self, data: bytes):
        if self._connected:
            self._client.publish(IMG, data, retain=True)
