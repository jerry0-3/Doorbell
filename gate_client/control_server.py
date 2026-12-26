"""
Local-only IPC control server (Unix Domain Socket on Linux, optional localhost TCP in tests)
allowing `gate-ctl` over SSH to inspect and test all functions of the running `gate_client`
daemon without `Device or resource busy` conflicts on GPIO / UART / V4L2.
"""

import base64
import json
import logging
import os
from pathlib import Path
import socket
import threading
import time
from typing import Any, Dict, Optional, Tuple

from central_client import CentralClient, central_client
from config import config_manager
from hardware import (
    get_led_mode_name,
    open_gate,
    play_named_sound,
    read_button_state,
    read_mailbox_sensor,
    set_diagnostic_led_pattern,
    set_mailbox_led,
    trigger_buzzer_beeps,
)
from mailbox_monitor import get_current_mailbox_state
from media_bridge import media_bridge
from rfid_reader import get_recent_rfid_reads, verify_tag_with_server

logger = logging.getLogger("vbram_log")


def parse_control_endpoint(endpoint: str) -> Tuple[str, Any]:
    """
    Parses either a Unix socket file path (`/run/doorbell/gate-ctl.sock`)
    or a loopback TCP endpoint (`tcp://127.0.0.1:19876`, used in cross-platform tests).
    """
    if endpoint.startswith("tcp://"):
        host_port = endpoint[len("tcp://") :]
        host, port_s = host_port.rsplit(":", 1)
        return "tcp", (host, int(port_s))
    return "unix", endpoint


class LocalControlServer:
    """Thread-safe local IPC server executing diagnostic commands inside the running daemon."""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        client: CentralClient = central_client,
    ) -> None:
        self._endpoint = endpoint or config_manager.settings.control_socket_path
        self._client = client
        self._started_at = time.time()
        self._server_sock: Optional[socket.socket] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.bound_endpoint: str = self._endpoint

    def start_background(self) -> bool:
        """Binds the local Unix or loopback TCP socket and starts the listener thread."""
        kind, addr = parse_control_endpoint(self._endpoint)
        if kind == "unix" and not hasattr(socket, "AF_UNIX"):
            logger.info("AF_UNIX not supported on this OS — skipping Unix control socket.")
            return False

        try:
            if kind == "unix":
                sock_path = Path(str(addr))
                sock_path.parent.mkdir(parents=True, exist_ok=True)
                if sock_path.exists():
                    sock_path.unlink()
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(str(sock_path))
                try:
                    os.chmod(str(sock_path), 0o660)
                except OSError:
                    pass
                self.bound_endpoint = str(sock_path)
            else:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(addr)
                host, actual_port = srv.getsockname()
                self.bound_endpoint = f"tcp://{host}:{actual_port}"

            srv.listen(5)
            srv.settimeout(0.5)
            self._server_sock = srv
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._accept_loop, name="GateCtlSocketThread", daemon=True
            )
            self._thread.start()
            logger.info("Local gate-ctl socket ready at %s", self.bound_endpoint)
            return True
        except OSError as err:
            logger.warning("Could not bind local gate-ctl socket (%s): %s", self._endpoint, err)
            return False

    def stop(self) -> None:
        """Stops the IPC accept loop, closes the socket, and unlinks any Unix socket file."""
        self._stop_event.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)

        kind, addr = parse_control_endpoint(self.bound_endpoint)
        if kind == "unix" and os.path.exists(str(addr)):
            try:
                os.unlink(str(addr))
            except OSError:
                pass

    def _accept_loop(self) -> None:
        """Accepts incoming `gate-ctl` client connections and spawns handler threads."""
        assert self._server_sock is not None
        while not self._stop_event.is_set():
            try:
                conn, _ = self._server_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_conn, args=(conn,), daemon=True
            ).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        """Reads a single newline-delimited JSON request, dispatches it, and writes the JSON reply."""
        with conn:
            conn.settimeout(30.0)
            try:
                buf = b""
                while b"\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                if not buf:
                    return
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
                resp = self.dispatch_action(req)
            except Exception as err:
                resp = {"ok": False, "error": str(err)}

            try:
                conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            except OSError:
                pass

    def dispatch_action(self, req: Dict[str, Any]) -> Dict[str, Any]:
        """Executes a diagnostic or hardware test action (`status`, `unlock`, `leds`, `snapshot`, etc.)."""
        action = req.get("action")

        if action == "status":
            return {
                "ok": True,
                "uptime_sec": round(time.time() - self._started_at, 1),
                "central": self._client.get_status(),
                "media": media_bridge.get_status(),
                "button_pressed": read_button_state() == "1",
                "led_mode": get_led_mode_name(),
                "mailbox_enabled": config_manager.settings.mailbox.enabled,
                "mailbox_sensor_raw": read_mailbox_sensor(),
                "mailbox_confirmed_state": get_current_mailbox_state(),
                "serial_buttons": {
                    "enabled": config_manager.settings.serial_buttons.enabled,
                    "all_code": config_manager.settings.serial_buttons.all_code,
                    "targets": [
                        {
                            "code": t.code,
                            "target_id": t.target_id,
                            "comment": t.comment,
                        }
                        for t in config_manager.settings.serial_buttons.targets
                    ],
                },
                "recent_rfid_reads": get_recent_rfid_reads(),
            }

        if action == "unlock":
            duration = req.get("duration")
            dur_f = float(duration) if duration is not None else None
            open_gate(duration_override=dur_f)
            return {"ok": True, "message": f"Gate relay triggered (duration={dur_f or config_manager.settings.gate_hold_time_sec}s)"}

        if action == "leds":
            mode = str(req.get("mode") or "normal")
            set_diagnostic_led_pattern(mode, duration_sec=float(req.get("duration", 3.0)))
            return {"ok": True, "mode": mode}

        if action == "buzzer":
            cnt = int(req.get("count", 2))
            trigger_buzzer_beeps(count=cnt)
            return {"ok": True, "beeps": cnt}

        if action == "read_button":
            return {"ok": True, "pressed": read_button_state() == "1"}

        if action == "mailbox":
            sub = str(req.get("sub") or "read")
            if sub == "read":
                return {
                    "ok": True,
                    "enabled": config_manager.settings.mailbox.enabled,
                    "sensor_active": read_mailbox_sensor(),
                    "confirmed": get_current_mailbox_state(),
                }
            if sub == "led-on":
                set_mailbox_led(True)
                return {"ok": True, "led": True}
            if sub == "led-off":
                set_mailbox_led(False)
                return {"ok": True, "led": False}
            if sub == "sim-full":
                sent = self._client.report_mailbox_state(True)
                return {"ok": sent, "simulated_has_mail": True}
            if sub == "sim-empty":
                sent = self._client.report_mailbox_state(False)
                return {"ok": sent, "simulated_has_mail": False}
            return {"ok": False, "error": f"Unknown mailbox sub-action: {sub}"}

        if action == "audio":
            key = str(req.get("sound") or "confirm")
            ok = play_named_sound(key)
            return {"ok": ok, "sound": key}

        if action == "audio_loopback":
            sec = float(req.get("seconds", 4.0))
            ok, msg = media_bridge.run_audio_loopback_test(seconds=sec)
            return {"ok": ok, "message": msg}

        if action == "snapshot":
            t0 = time.monotonic()
            jpeg = media_bridge.capture_snapshot_jpeg()
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            if not jpeg:
                return {"ok": False, "error": "Camera snapshot returned no data (check /dev/videoX)"}
            return {
                "ok": True,
                "size_bytes": len(jpeg),
                "elapsed_ms": elapsed_ms,
                "jpeg_b64": base64.b64encode(jpeg).decode("ascii"),
            }

        if action == "rfid_verify":
            tag = str(req.get("tag_hex") or "")
            granted = verify_tag_with_server(tag)
            return {"ok": True, "tag_hex": tag.upper(), "granted": granted}

        if action == "rfid_recent":
            return {"ok": True, "reads": get_recent_rfid_reads()}

        if action == "ring":
            include_snap = bool(req.get("include_snapshot", True))
            target_id = req.get("target_id")
            button_label = req.get("button_label")
            res = self._client.send_ring(
                include_snapshot=include_snap,
                target_id=str(target_id) if target_id else None,
                button_label=str(button_label) if button_label else None,
            )
            if res is None:
                return {"ok": False, "error": "Failed sending RING request to Centrala"}
            return {"ok": True, "central_response": res}

        if action == "webrtc_test":
            sec = float(req.get("seconds", 10.0))
            tok_data = self._client.request_test_webrtc_token()
            joined = media_bridge.join_call(
                call_id="diag_cli",
                livekit_url=tok_data["livekit_url"],
                livekit_token=tok_data["livekit_token"],
                room_name=tok_data["room_name"],
            )
            if not joined:
                return {"ok": False, "error": "LiveKit Python SDK is not installed"}
            time.sleep(max(1.0, sec))
            st = media_bridge.get_status()
            media_bridge.leave_call(call_id="diag_cli")
            return {
                "ok": True,
                "room_name": tok_data["room_name"],
                "published_video_frames": st.get("published_video_frames", 0),
            }

        return {"ok": False, "error": f"Unknown control action: {action}"}


def send_control_request(
    req: Dict[str, Any],
    endpoint: Optional[str] = None,
    timeout_sec: float = 30.0,
) -> Optional[Dict[str, Any]]:
    """Sends a JSON request to the running `gate_client` daemon over local IPC."""
    ep = endpoint or config_manager.settings.control_socket_path
    kind, addr = parse_control_endpoint(ep)
    if kind == "unix":
        if not hasattr(socket, "AF_UNIX") or not os.path.exists(str(addr)):
            return None
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    else:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

    with sock:
        sock.settimeout(timeout_sec)
        try:
            sock.connect(addr)
            sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
            if not buf:
                return None
            return json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        except OSError:
            return None
