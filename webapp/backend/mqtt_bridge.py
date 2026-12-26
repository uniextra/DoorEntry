"""
Puente MQTT con Home Assistant Auto-Discovery para DoorEntry (BTicino Classe 100X).

Permite integrar el videoportero en Home Assistant SIN necesidad de rootear el hardware
ni depender de la migración a Netatmo:
- binary_sensor: Timbre entrante (ringing)
- sensor: Estado de llamada (standby / ringing / connected)
- button: Abrir puerta principal (PE0), Abrir cerradura 2 (PE1), Luz de escalera,
          Atender llamada, Colgar, Ver PE0, Ver PE1, Detener vídeo
- switch: Silenciar timbre físico (OpenWebNet *#8**#33*0/1##)
- select: Cámara activa (Standby / PE0 / PE1)
- camera: Ambas cámaras (PE0 Exterior y PE1 Interior) con retención de última foto.
          Nota física: en el bus SCS de 2 hilos solo transmite una cámara en directo a la vez;
          la otra conserva su último fotograma retenido en el broker MQTT.
"""

import asyncio
import json
import logging
import os
import threading
import time
from typing import Any, Callable, Coroutine, Dict, Optional

logger = logging.getLogger("mqtt_bridge")

try:
    import paho.mqtt.client as mqtt  # type: ignore
    PAHO_AVAILABLE = True
except ImportError:
    mqtt = None
    PAHO_AVAILABLE = False


class MqttBridge:
    """Gestiona la conexión MQTT, Auto-Discovery de Home Assistant y publicación de estado/vídeo."""

    def __init__(
        self,
        device_id: str = "classe100x",
        device_name: str = "Door Entry Classe 100X",
    ):
        self.host = os.environ.get("MQTT_HOST", "").strip()
        self.port = int(os.environ.get("MQTT_PORT", "1883"))
        self.username = os.environ.get("MQTT_USERNAME", "")
        self.password = os.environ.get("MQTT_PASSWORD", "")
        self.use_tls = os.environ.get("MQTT_TLS", "false").lower() in ("1", "true", "yes")
        self.base_topic = os.environ.get("MQTT_PREFIX", "doorentry").strip().strip("/")
        self.discovery_prefix = os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant").strip().strip("/")
        self.camera_fps = max(0.2, min(10.0, float(os.environ.get("MQTT_CAMERA_FPS", "2.0"))))

        explicit_enabled = os.environ.get("MQTT_ENABLED", "").strip().lower()
        if explicit_enabled in ("0", "false", "no"):
            self.enabled = False
        else:
            self.enabled = bool(self.host)

        raw_id = (device_id or "classe100x").lower()
        self.device_id = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in raw_id)[:32] or "classe100x"
        self.device_name = device_name
        self.prefix = f"{self.base_topic}/{self.device_id}"

        self._client: Optional[Any] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._command_handler: Optional[Callable[[str, str], Coroutine[Any, Any, None]]] = None
        self._connected = False
        self._last_frame_publish = {0: 0.0, 1: 0.0}
        self._lock = threading.Lock()
        self._state_cache: Dict[str, str] = {}

    @property
    def connected(self) -> bool:
        return self._connected

    def _device_info(self) -> Dict[str, Any]:
        return {
            "identifiers": [f"doorentry_{self.device_id}"],
            "name": self.device_name,
            "manufacturer": "Legrand / BTicino (DoorEntry Bridge)",
            "model": "Classe 100X (Cloud/mTLS, No-Root)",
        }

    def start(
        self,
        loop: asyncio.AbstractEventLoop,
        command_handler: Callable[[str, str], Coroutine[Any, Any, None]],
    ) -> bool:
        """Arranca el cliente MQTT en segundo plano si MQTT_HOST está configurado."""
        if not self.enabled:
            logger.info("MQTT Bridge desactivado (configure MQTT_HOST para activar Home Assistant Discovery).")
            return False

        if not PAHO_AVAILABLE:
            logger.warning("paho-mqtt no está instalado. Instale paho-mqtt>=2.1.0 para habilitar MQTT.")
            return False

        self._loop = loop
        self._command_handler = command_handler

        client_id = f"doorentry_{self.device_id}_{os.getpid()}"
        if hasattr(mqtt, "CallbackAPIVersion"):
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=client_id)
        else:
            client = mqtt.Client(client_id=client_id)

        if self.username:
            client.username_pw_set(self.username, self.password)
        if self.use_tls:
            client.tls_set()

        client.will_set(f"{self.prefix}/availability", payload="offline", qos=1, retain=True)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message

        self._client = client
        try:
            client.connect_async(self.host, self.port, keepalive=60)
            client.loop_start()
            logger.info(f"MQTT Bridge iniciando conexión a {self.host}:{self.port} (prefix={self.prefix})")
            return True
        except Exception as e:
            logger.error(f"Error iniciando MQTT Bridge: {e}")
            return False

    def stop(self):
        """Publica offline y detiene el cliente MQTT limpiamente."""
        if self._client:
            try:
                if self._connected:
                    self._client.publish(f"{self.prefix}/availability", payload="offline", qos=1, retain=True)
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
        self._connected = False

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        rc = getattr(reason_code, "value", reason_code)
        if rc == 0:
            self._connected = True
            logger.info("MQTT conectado correctamente. Publicando descubrimiento de Home Assistant...")
            client.subscribe(f"{self.prefix}/cmd/#", qos=1)
            client.publish(f"{self.prefix}/availability", payload="online", qos=1, retain=True)
            self.publish_discovery()
            # Publicar estado inicial por defecto
            self.publish_call_state("standby")
            self.publish_ringer_muted(False)
            self.publish_active_camera("Standby")
        else:
            logger.warning(f"Fallo conectando a MQTT broker (reason_code={reason_code})")

    def _on_disconnect(self, client, userdata, disconnect_flags, reason_code=None, properties=None):
        self._connected = False
        logger.warning(f"MQTT desconectado (reason_code={reason_code}). Reintento automático activo.")

    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        payload = msg.payload.decode("utf-8", errors="ignore").strip()
        cmd_prefix = f"{self.prefix}/cmd/"
        if not topic.startswith(cmd_prefix):
            return
        action = topic[len(cmd_prefix):]
        logger.info(f"Comando MQTT recibido: {action} = {payload!r}")
        if self._loop and self._command_handler and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(self._command_handler(action, payload), self._loop)

    def _pub_cfg(self, component: str, object_id: str, config: Dict[str, Any]):
        if not self._client:
            return
        topic = f"{self.discovery_prefix}/{component}/doorentry_{self.device_id}/{object_id}/config"
        payload = {
            "unique_id": f"doorentry_{self.device_id}_{object_id}",
            "availability_topic": f"{self.prefix}/availability",
            "device": self._device_info(),
            **config,
        }
        self._client.publish(topic, payload=json.dumps(payload), qos=1, retain=True)

    def publish_discovery(self):
        """Publica todas las entidades MQTT Discovery compatibles con Home Assistant."""
        # Binary Sensor: Timbre entrante
        self._pub_cfg("binary_sensor", "doorbell", {
            "name": "Doorbell",
            "state_topic": f"{self.prefix}/state/doorbell",
            "device_class": "sound",
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": "mdi:doorbell-video",
        })

        # Sensor: Estado de llamada
        self._pub_cfg("sensor", "call_state", {
            "name": "Call State",
            "state_topic": f"{self.prefix}/state/call_state",
            "icon": "mdi:phone-in-talk",
        })

        # Switch: Silenciar timbre físico
        self._pub_cfg("switch", "ringer_mute", {
            "name": "Ringer Mute",
            "state_topic": f"{self.prefix}/state/ringer_mute",
            "command_topic": f"{self.prefix}/cmd/ringer_mute",
            "payload_on": "ON",
            "payload_off": "OFF",
            "icon": "mdi:bell-off",
        })

        # Select: Cámara activa en el bus SCS de 2 hilos
        self._pub_cfg("select", "active_camera", {
            "name": "Active Camera",
            "state_topic": f"{self.prefix}/state/active_camera",
            "command_topic": f"{self.prefix}/cmd/active_camera",
            "options": ["Standby", "PE0", "PE1"],
            "icon": "mdi:cctv",
        })

        # Botones de acción
        buttons = [
            ("unlock_door", "Unlock Main Door (PE0)", "mdi:door-open"),
            ("unlock_door_secondary", "Unlock Secondary Door (PE1)", "mdi:gate-open"),
            ("stair_light", "Staircase Light", "mdi:lightbulb-on"),
            ("answer_call", "Answer Call", "mdi:phone"),
            ("hangup_call", "Hang Up / Stop Video", "mdi:phone-hangup"),
            ("view_pe0", "View Exterior (PE0)", "mdi:video"),
            ("view_pe1", "View Interior (PE1)", "mdi:video-outline"),
        ]
        for obj_id, name, icon in buttons:
            self._pub_cfg("button", obj_id, {
                "name": name,
                "command_topic": f"{self.prefix}/cmd/{obj_id}",
                "payload_press": "PRESS",
                "icon": icon,
            })

        # Dos entidades de cámara (PE0 Exterior y PE1 Interior)
        # Cada una conserva su último fotograma retenido en MQTT.
        self._pub_cfg("camera", "camera_pe0", {
            "name": "Camera Exterior (PE0)",
            "topic": f"{self.prefix}/camera/pe0/image",
        })
        self._pub_cfg("camera", "camera_pe1", {
            "name": "Camera Interior (PE1)",
            "topic": f"{self.prefix}/camera/pe1/image",
        })

        logger.info("Entidades MQTT Discovery publicadas en Home Assistant (incluye PE0 y PE1).")

    def _publish_state(self, key: str, value: str, retain: bool = True):
        if not self._client or not self._connected:
            return
        with self._lock:
            if self._state_cache.get(key) == value:
                return
            self._state_cache[key] = value
        self._client.publish(f"{self.prefix}/state/{key}", payload=value, qos=1, retain=retain)

    def publish_call_state(self, call_state: str):
        """Actualiza sensor call_state y binary_sensor doorbell."""
        state_val = (call_state or "standby").lower()
        self._publish_state("call_state", state_val)
        self._publish_state("doorbell", "ON" if state_val == "ringing" else "OFF")

    def publish_ringer_muted(self, muted: bool):
        self._publish_state("ringer_mute", "ON" if muted else "OFF")

    def publish_active_camera(self, camera_label: str):
        """Actualiza el select active_camera ('Standby', 'PE0' o 'PE1')."""
        self._publish_state("active_camera", camera_label)

    def publish_camera_frame(self, camera_index: int, jpeg_bytes: bytes):
        """Publica un fotograma JPEG en el tópico de la cámara correspondiente (con throttling)."""
        if not self._client or not self._connected or not jpeg_bytes:
            return
        idx = 1 if camera_index == 1 else 0
        min_interval = 1.0 / self.camera_fps
        now = time.monotonic()
        with self._lock:
            if now - self._last_frame_publish.get(idx, 0.0) < min_interval:
                return
            self._last_frame_publish[idx] = now
        topic = f"{self.prefix}/camera/pe{idx}/image"
        try:
            self._client.publish(topic, payload=jpeg_bytes, qos=0, retain=True)
        except Exception as e:
            logger.debug(f"Aviso publicando frame MQTT PE{idx}: {e}")

    def get_status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "paho_available": PAHO_AVAILABLE,
            "connected": self._connected,
            "broker": f"{self.host}:{self.port}" if self.host else None,
            "prefix": self.prefix,
            "discovery_prefix": self.discovery_prefix,
            "camera_fps": self.camera_fps,
        }
