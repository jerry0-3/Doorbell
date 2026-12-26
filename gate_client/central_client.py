"""
Persistent WebSocket control client and HTTP reporter connecting `gate_client` to DoorbellCentral.
"""

import asyncio
import json
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional

import requests
import websockets

from config import config_manager
from hardware import cancel_doorbell_waiting, open_gate, play_named_sound
from mailbox_monitor import get_current_mailbox_state
from media_bridge import media_bridge

logger = logging.getLogger("vbram_log")


class CentralClient:
    """
    Maintains an auto-reconnecting LAN WebSocket connection to DoorbellCentral
    and sends HTTP requests for doorbell rings (with optional JPEG snapshot) and mailbox updates.
    """

    def __init__(
        self,
        *,
        snapshot_provider: Optional[Callable[[], Optional[bytes]]] = None,
    ) -> None:
        self._snapshot_provider = snapshot_provider or media_bridge.capture_snapshot_jpeg
        self._ws_connected = False
        self._last_connected_at: Optional[float] = None
        self._last_error: Optional[str] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    @property
    def is_ws_connected(self) -> bool:
        """Returns `True` if the control WebSocket to DoorbellCentral is currently open."""
        return self._ws_connected

    def get_status(self) -> Dict[str, Any]:
        """Returns diagnostic metadata about the Centrala connection for `gate-ctl status`."""
        cfg = config_manager.settings.central
        return {
            "gate_id": cfg.gate_id,
            "central_base_url": cfg.effective_base_url,
            "central_ws_url": cfg.effective_ws_url,
            "ws_connected": self._ws_connected,
            "last_error": self._last_error,
        }

    def start_background(self) -> None:
        """Starts the auto-reconnecting WebSocket client in a daemon thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_thread, name="CentralWSThread", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Signals the WebSocket loop to stop and waits briefly for thread termination."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _run_thread(self) -> None:
        """Entry point for the background thread running the asyncio WebSocket event loop."""
        asyncio.run(self._ws_loop())

    async def _ws_loop(self) -> None:
        """Maintains a persistent authenticated WebSocket with exponential reconnect backoff."""
        backoff = config_manager.settings.central.reconnect_min_sec
        while not self._stop_event.is_set():
            cfg = config_manager.settings.central
            ws_url = cfg.effective_ws_url
            headers = {"X-Gate-Secret": cfg.shared_secret}

            try:
                async with websockets.connect(
                    ws_url,
                    additional_headers=headers,
                    ping_interval=None,
                    open_timeout=5.0,
                    close_timeout=2.0,
                ) as ws:
                    self._ws_connected = True
                    self._last_connected_at = time.time()
                    self._last_error = None
                    backoff = cfg.reconnect_min_sec
                    logger.info("Connected to DoorbellCentral WebSocket (%s).", ws_url)

                    hello_msg: Dict[str, Any] = {
                        "type": "hello",
                        "capabilities": media_bridge.get_status(),
                    }
                    mb_state = get_current_mailbox_state()
                    if mb_state is not None:
                        hello_msg["mailbox_has_mail"] = mb_state
                    await ws.send(json.dumps(hello_msg))

                    last_ping = time.monotonic()
                    while not self._stop_event.is_set():
                        timeout = max(0.5, cfg.ping_interval_sec - (time.monotonic() - last_ping))
                        try:
                            raw_msg = await asyncio.wait_for(ws.recv(), timeout=timeout)
                            data = json.loads(raw_msg)
                            await asyncio.to_thread(self.handle_command, data)
                        except asyncio.TimeoutError:
                            await ws.send(json.dumps({"type": "ping"}))
                            last_ping = time.monotonic()

            except Exception as err:
                self._ws_connected = False
                self._last_error = str(err)
                if not self._stop_event.is_set():
                    logger.warning(
                        "Central WebSocket disconnected (%s). Reconnecting in %.1fs...",
                        err,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    backoff = min(cfg.reconnect_max_sec, backoff * 2.0)
            finally:
                self._ws_connected = False

    def handle_command(self, message: Dict[str, Any]) -> None:
        """Executes a command sent by DoorbellCentral (`unlock`, `join_call`, `leave_call`, `play_audio`, `ring_ended`)."""
        cmd = message.get("cmd")
        if cmd in ("hello_ack", "pong"):
            return

        logger.info("Received command from Centrala: cmd='%s'", cmd)

        if cmd == "unlock":
            cancel_doorbell_waiting()
            media_bridge.set_mic_muted(True)
            try:
                open_gate()
            finally:
                media_bridge.set_mic_muted(False)

        elif cmd == "ring_ended":
            cancel_doorbell_waiting()

        elif cmd == "join_call":
            cancel_doorbell_waiting()
            livekit_url = message.get("livekit_url")
            livekit_token = message.get("livekit_token")
            room_name = message.get("room_name")
            call_id = message.get("call_id") or "unknown"
            if livekit_url and livekit_token and room_name:
                media_bridge.join_call(
                    call_id=str(call_id),
                    livekit_url=str(livekit_url),
                    livekit_token=str(livekit_token),
                    room_name=str(room_name),
                )
            else:
                logger.error("Incomplete join_call command payload: %s", message)

        elif cmd == "leave_call":
            media_bridge.leave_call(call_id=message.get("call_id"))

        elif cmd == "play_audio":
            sound_key = str(message.get("sound") or "transfer")
            play_named_sound(sound_key)

        else:
            logger.warning("Ignored unknown command from Centrala: %s", cmd)

    # =====================================================================
    # Outbound HTTP Calls to Centrala
    # =====================================================================

    def _headers(self) -> Dict[str, str]:
        """Builds HTTP authentication headers containing the gate's `X-Gate-Secret`."""
        return {"X-Gate-Secret": config_manager.settings.central.shared_secret}

    def send_ring(
        self,
        include_snapshot: bool = True,
        target_id: Optional[str] = None,
        button_label: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Captures an optional JPEG snapshot and notifies Centrala of a doorbell press:
          - general ring (`target_id=None` or `'all'`): `POST /internal/gates/{gate_id}/ring`
          - targeted button ring (`target_id='pietro_1'`): `POST /internal/gates/{gate_id}/ring/{target_id}`
        """
        cfg = config_manager.settings.central
        clean_target = (target_id or "").strip()
        if clean_target and clean_target != "all":
            url = f"{cfg.effective_base_url}/internal/gates/{cfg.gate_id}/ring/{clean_target}"
        else:
            url = f"{cfg.effective_base_url}/internal/gates/{cfg.gate_id}/ring"

        params: Dict[str, str] = {}
        if button_label and button_label.strip():
            params["label"] = button_label.strip()

        snapshot_bytes: Optional[bytes] = None
        if include_snapshot:
            try:
                snapshot_bytes = self._snapshot_provider()
            except Exception as err:
                logger.warning("Snapshot capture failed (proceeding with ring anyway): %s", err)

        try:
            if snapshot_bytes:
                resp = requests.post(
                    url,
                    headers=self._headers(),
                    params=params or None,
                    files={"snapshot": ("snapshot.jpg", snapshot_bytes, "image/jpeg")},
                    timeout=cfg.request_timeout_sec,
                )
            else:
                resp = requests.post(
                    url,
                    headers=self._headers(),
                    params=params or None,
                    timeout=cfg.request_timeout_sec,
                )
            resp.raise_for_status()
            body = resp.json()
            logger.info(
                "Doorbell RING accepted by Centrala (call_id=%s, target=%s, snapshot=%s).",
                body.get("call_id"),
                clean_target or "all",
                bool(snapshot_bytes),
            )
            return body
        except requests.RequestException as err:
            logger.error("Failed sending RING to Centrala (%s): %s", url, err)
            return None

    def report_mailbox_state(self, has_mail: bool) -> bool:
        """Posts a mailbox occupancy transition (`has_mail`) to DoorbellCentral."""
        cfg = config_manager.settings.central
        url = f"{cfg.effective_base_url}/internal/gates/{cfg.gate_id}/mailbox"
        try:
            resp = requests.post(
                url,
                headers=self._headers(),
                json={"has_mail": has_mail},
                timeout=cfg.request_timeout_sec,
            )
            resp.raise_for_status()
            return True
        except requests.RequestException as err:
            logger.error("Failed reporting mailbox state (%s) to Centrala: %s", has_mail, err)
            return False

    def ping_central_http(self) -> Dict[str, Any]:
        """Verifies gate HTTP authentication and returns Centrala's view of this gate."""
        cfg = config_manager.settings.central
        url = f"{cfg.effective_base_url}/internal/gates/{cfg.gate_id}/ping"
        resp = requests.post(url, headers=self._headers(), timeout=cfg.request_timeout_sec)
        resp.raise_for_status()
        return resp.json()

    def request_test_webrtc_token(self) -> Dict[str, Any]:
        """Requests a short-lived diagnostic LiveKit room token from DoorbellCentral."""
        cfg = config_manager.settings.central
        url = f"{cfg.effective_base_url}/internal/gates/{cfg.gate_id}/test-webrtc"
        resp = requests.post(url, headers=self._headers(), timeout=cfg.request_timeout_sec)
        resp.raise_for_status()
        return resp.json()


central_client = CentralClient()
