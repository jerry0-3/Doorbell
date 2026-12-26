#!/usr/bin/env python3
"""
`gate-ctl` — Remote SSH diagnostic and hardware/network self-test CLI for `gate_client`.

Automatically communicates with the running `doorbell.service` daemon over the local
Unix Domain Socket (`/run/doorbell/gate-ctl.sock`) to avoid GPIO/UART lock conflicts,
or executes directly in `--standalone` mode when the service is stopped.
"""

import argparse
import base64
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import time
from typing import Any, Dict, List, Optional

# Zapewnienie dostępu do modułów gate_client i common niezależnie od katalogu roboczego SSH
THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parent
for p in (str(THIS_DIR), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from central_client import central_client  # noqa: E402
from config import config_manager  # noqa: E402
from control_server import LocalControlServer, send_control_request  # noqa: E402
from hardware import cleanup_gpio, init_gpio  # noqa: E402
from media_bridge import media_bridge  # noqa: E402
from rfid_reader import extract_tag_from_frame  # noqa: E402


def _print_check(label: str, status: str, detail: str) -> None:
    """Formats and prints a single aligned check line in `gate-ctl doctor` output."""
    tag = {"OK": "[ OK ]", "WARN": "[WARN]", "FAIL": "[FAIL]"}.get(status, f"[{status}]")
    print(f"  {tag} {label:<28} {detail}")


def run_doctor(socket_path: Optional[str]) -> int:
    """Comprehensive health audit of configuration, GPIO, camera, AEC audio, RFID, and Centrala."""
    cfg = config_manager.settings
    failures = 0
    print(f"=== Gate Diagnostic Report (gate_id='{cfg.central.gate_id}') ===")

    # 1. Konfiguracja
    secret_ok = cfg.central.shared_secret != "CHANGE_ME_FROM_ADMIN_PANEL" and len(cfg.central.shared_secret) >= 8
    _print_check(
        "Config & Gate Secret",
        "OK" if secret_ok else "WARN",
        f"central={cfg.central.effective_base_url}"
        + ("" if secret_ok else " (shared_secret is still default placeholder!)"),
    )

    # 2. Działający demon (Unix Socket)
    daemon_status = send_control_request({"action": "status"}, endpoint=socket_path, timeout_sec=3.0)
    if daemon_status and daemon_status.get("ok"):
        ws_ok = daemon_status["central"]["ws_connected"]
        _print_check(
            "Daemon & Central WS",
            "OK" if ws_ok else "WARN",
            f"Daemon running (uptime={daemon_status['uptime_sec']}s, ws_connected={ws_ok})",
        )
    else:
        _print_check(
            "Daemon IPC Socket",
            "WARN",
            f"No running daemon responded at {socket_path or cfg.control_socket_path}",
        )

    # 3. GPIO
    chip_exists = os.path.exists(cfg.gpio.chip_path)
    _print_check(
        "GPIO Chip",
        "OK" if chip_exists else "WARN",
        f"{cfg.gpio.chip_path} (button={cfg.gpio.button.line}, gate={cfg.gpio.gate.line})",
    )

    # 4. Kamera USB
    if cfg.media.camera_enabled:
        cam_exists = cfg.media.camera_device.isdigit() or os.path.exists(cfg.media.camera_device)
        st_media = media_bridge.get_status()
        _print_check(
            "USB Camera & OpenCV",
            "OK" if (cam_exists and st_media["has_opencv"]) else "WARN",
            f"device={cfg.media.camera_device} ({cfg.media.width}x{cfg.media.height}@{cfg.media.fps}fps), opencv={st_media['has_opencv']}",
        )
    else:
        _print_check("USB Camera", "OK", "Disabled in configuration")

    # 5. Audio + PipeWire AEC + LiveKit SDK
    player = shutil.which("pw-play") or shutil.which("paplay") or shutil.which("aplay")
    st_media = media_bridge.get_status()
    _print_check(
        "Audio & LiveKit SDK",
        "OK" if (player and st_media["has_livekit_sdk"]) else "WARN",
        f"player={player or 'NONE'}, livekit_sdk={st_media['has_livekit_sdk']}, sounddevice={st_media['has_sounddevice']}",
    )

    # 6. RFID + auth_server
    if cfg.rfid.enabled:
        pem_ok = os.path.isfile(cfg.rfid.aes_key_pem_path)
        uart_ok = os.path.exists(cfg.rfid.serial_port)
        tcp_ok = False
        try:
            with socket.create_connection(
                (cfg.rfid.auth_server_ip, cfg.rfid.auth_server_port), timeout=2.0
            ):
                tcp_ok = True
        except OSError:
            tcp_ok = False

        rfid_status = "OK" if (pem_ok and uart_ok and tcp_ok) else "WARN"
        _print_check(
            "RFID & auth_server",
            rfid_status,
            f"uart={cfg.rfid.serial_port}({uart_ok}), pem={pem_ok}, auth_tcp={cfg.rfid.auth_server_ip}:{cfg.rfid.auth_server_port}({tcp_ok})",
        )

    sb = cfg.serial_buttons
    _print_check(
        "UART Serial Buttons",
        "OK",
        f"enabled={sb.enabled}, all_code={sb.all_code or 'None'}, targets={len(sb.targets)}",
    )

    # 7. Centrala HTTP Ping
    try:
        ping_res = central_client.ping_central_http()
        _print_check(
            "Centrala HTTP Auth",
            "OK",
            f"Authenticated as '{ping_res.get('display_name')}' (server sees ws={ping_res.get('ws_connected')})",
        )
    except Exception as err:
        failures += 1
        _print_check("Centrala HTTP Auth", "FAIL", str(err))

    return 1 if failures > 0 else 0


def _execute_action(
    req: Dict[str, Any],
    *,
    standalone: bool,
    socket_path: Optional[str],
    init_hw_in_standalone: bool = False,
) -> Dict[str, Any]:
    """Routes a diagnostic action through the live daemon socket, falling back to standalone mode."""
    if not standalone:
        resp = send_control_request(req, endpoint=socket_path)
        if resp is not None:
            return resp
        print(
            "[INFO] Daemon socket unavailable — falling back to standalone execution.",
            file=sys.stderr,
        )

    local_srv = LocalControlServer(endpoint=socket_path)
    if init_hw_in_standalone:
        init_gpio()
    try:
        return local_srv.dispatch_action(req)
    finally:
        if init_hw_in_standalone:
            cleanup_gpio()


def build_parser() -> argparse.ArgumentParser:
    """Constructs the `gate-ctl` CLI argument parser with all `doctor`, `status`, and `test` subcommands."""
    parser = argparse.ArgumentParser(
        prog="gate-ctl",
        description="Remote SSH testing & diagnostic tool for Doorbell gate_client.",
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Override local daemon control socket path (default from config).",
    )
    parser.add_argument(
        "--standalone",
        action="store_true",
        help="Execute directly without contacting the running systemd daemon (stop service first for GPIO/UART).",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("doctor", help="Run full hardware, audio, RFID, and Centrala connectivity check.")
    sub.add_parser("status", help="Show live status of the running gate_client daemon.")

    test_p = sub.add_parser("test", help="Execute a specific functional self-test.")
    tsub = test_p.add_subparsers(dest="test_name", required=True)

    p_unlock = tsub.add_parser("unlock", help="Trigger gate relay, LEDs, and open sound.")
    p_unlock.add_argument("--duration", type=float, default=None, help="Hold relay for N seconds.")

    p_leds = tsub.add_parser("leds", help="Test status LED patterns.")
    p_leds.add_argument(
        "--mode",
        choices=["normal", "waiting", "rfid-ok", "rfid-fail"],
        default="waiting",
    )
    p_leds.add_argument("--duration", type=float, default=3.0)

    p_buz = tsub.add_parser("buzzer", help="Trigger test beeps on the GPIO buzzer.")
    p_buz.add_argument("--count", type=int, default=2)

    p_btn = tsub.add_parser("button", help="Monitor physical doorbell button presses in real time.")
    p_btn.add_argument("--timeout", type=float, default=15.0)

    p_mb = tsub.add_parser("mailbox", help="Inspect or simulate mailbox sensor and LED.")
    p_mb.add_argument(
        "sub_action",
        nargs="?",
        choices=["read", "led-on", "led-off", "sim-full", "sim-empty"],
        default="read",
    )

    p_aud = tsub.add_parser("audio", help="Play a configured WAV prompt.")
    p_aud.add_argument(
        "sound",
        choices=["confirm", "reject", "gate_open", "doorbell", "transfer"],
    )

    p_loop = tsub.add_parser(
        "audio-loopback",
        help="Record from microphone (AEC) and play back on speaker.",
    )
    p_loop.add_argument("--seconds", type=float, default=4.0)

    p_snap = tsub.add_parser("snapshot", help="Capture a JPEG snapshot from the USB camera.")
    p_snap.add_argument("--out", default="/tmp/gate_snapshot.jpg", help="Output JPEG file path.")

    p_rfid_v = tsub.add_parser("rfid-verify", help="Verify a 12-char HEX tag against auth_server.")
    p_rfid_v.add_argument("tag_hex", help="12-character hexadecimal RFID tag (e.g. 00001234ABCD).")

    p_rfid_l = tsub.add_parser("rfid-listen", help="Watch live RFID card scans.")
    p_rfid_l.add_argument("--timeout", type=float, default=15.0)

    p_ring = tsub.add_parser("ring", help="Simulate a real doorbell press sent to Centrala.")
    p_ring.add_argument(
        "--target",
        default=None,
        help="Optional button target_id (e.g. 'pietro_1' or 'all'; omit for general ring).",
    )
    p_ring.add_argument(
        "--label",
        default=None,
        help="Optional human-readable label for a new button target.",
    )
    p_ring.add_argument("--no-snapshot", action="store_true", help="Skip attaching camera JPEG.")

    p_rtc = tsub.add_parser("webrtc", help="Join a diagnostic LiveKit room to test camera + AEC audio.")
    p_rtc.add_argument("--seconds", type=float, default=10.0)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    """Parses CLI arguments, executes the selected diagnostic command, and returns an exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "doctor":
        return run_doctor(args.socket)

    if args.command == "status":
        res = _execute_action(
            {"action": "status"},
            standalone=args.standalone,
            socket_path=args.socket,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    # Obsługa podkomend `gate-ctl test ...`
    tname = args.test_name

    if tname == "unlock":
        res = _execute_action(
            {"action": "unlock", "duration": args.duration},
            standalone=args.standalone,
            socket_path=args.socket,
            init_hw_in_standalone=True,
        )
        if args.standalone:
            time.sleep(args.duration or config_manager.settings.gate_hold_time_sec)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if tname == "leds":
        res = _execute_action(
            {"action": "leds", "mode": args.mode, "duration": args.duration},
            standalone=args.standalone,
            socket_path=args.socket,
            init_hw_in_standalone=True,
        )
        if args.standalone:
            time.sleep(args.duration)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if tname == "buzzer":
        res = _execute_action(
            {"action": "buzzer", "count": args.count},
            standalone=args.standalone,
            socket_path=args.socket,
            init_hw_in_standalone=True,
        )
        if args.standalone:
            time.sleep(args.count * 0.35)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if tname == "button":
        print(f"Monitoring doorbell button for {args.timeout:.1f}s (press Ctrl+C to stop)...")
        deadline = time.monotonic() + args.timeout
        last_state: Optional[bool] = None
        if args.standalone:
            init_gpio()
        try:
            while time.monotonic() < deadline:
                res = _execute_action(
                    {"action": "read_button"},
                    standalone=args.standalone,
                    socket_path=args.socket,
                )
                pressed = bool(res.get("pressed"))
                if pressed != last_state:
                    print(f"  [{time.strftime('%H:%M:%S')}] Button pressed = {pressed}")
                    last_state = pressed
                time.sleep(0.08)
        except KeyboardInterrupt:
            pass
        finally:
            if args.standalone:
                cleanup_gpio()
        return 0

    if tname == "mailbox":
        need_hw = args.sub_action in ("read", "led-on", "led-off")
        res = _execute_action(
            {"action": "mailbox", "sub": args.sub_action},
            standalone=args.standalone,
            socket_path=args.socket,
            init_hw_in_standalone=need_hw,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if tname == "audio":
        res = _execute_action(
            {"action": "audio", "sound": args.sound},
            standalone=args.standalone,
            socket_path=args.socket,
        )
        if args.standalone:
            time.sleep(2.5)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if tname == "audio-loopback":
        print(f"Recording & playing back {args.seconds:.1f}s audio sample...")
        res = _execute_action(
            {"action": "audio_loopback", "seconds": args.seconds},
            standalone=args.standalone,
            socket_path=args.socket,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if tname == "snapshot":
        res = _execute_action(
            {"action": "snapshot"},
            standalone=args.standalone,
            socket_path=args.socket,
        )
        if not res.get("ok"):
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 1
        jpeg_bytes = base64.b64decode(res["jpeg_b64"])
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(jpeg_bytes)
        print(
            f"Saved snapshot to {out_path} ({res['size_bytes']} bytes, captured in {res['elapsed_ms']} ms)."
        )
        return 0

    if tname == "rfid-verify":
        res = _execute_action(
            {"action": "rfid_verify", "tag_hex": args.tag_hex},
            standalone=args.standalone,
            socket_path=args.socket,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if tname == "rfid-listen":
        if args.standalone:
            import serial  # noqa: E402

            rfid_cfg = config_manager.settings.rfid
            print(f"Listening directly on UART {rfid_cfg.serial_port} for {args.timeout:.1f}s...")
            deadline = time.monotonic() + args.timeout
            with serial.Serial(rfid_cfg.serial_port, rfid_cfg.baudrate, timeout=0.5) as ser:
                while time.monotonic() < deadline:
                    b1 = ser.read(1)
                    if not b1:
                        continue
                    time.sleep(0.05)
                    raw = b1 + ser.read(ser.in_waiting)
                    tag = extract_tag_from_frame(raw)
                    print(f"  Raw={raw.hex()} -> Parsed tag={tag}")
            return 0

        print(f"Watching daemon RFID reads for {args.timeout:.1f}s...")
        seen_count = 0
        init_res = send_control_request({"action": "rfid_recent"}, endpoint=args.socket)
        if init_res and init_res.get("ok"):
            seen_count = len(init_res.get("reads", []))
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            cur = send_control_request({"action": "rfid_recent"}, endpoint=args.socket)
            if cur and cur.get("ok"):
                reads = cur.get("reads", [])
                if len(reads) > seen_count:
                    for item in reads[seen_count:]:
                        print(f"  [{item['timestamp']}] Tag={item['tag_hex']} granted={item['granted']}")
                    seen_count = len(reads)
            time.sleep(0.4)
        return 0

    if tname == "ring":
        res = _execute_action(
            {
                "action": "ring",
                "include_snapshot": not args.no_snapshot,
                "target_id": args.target,
                "button_label": args.label,
            },
            standalone=args.standalone,
            socket_path=args.socket,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if tname == "webrtc":
        print(f"Joining diagnostic LiveKit room for {args.seconds:.1f}s...")
        res = _execute_action(
            {"action": "webrtc_test", "seconds": args.seconds},
            standalone=args.standalone,
            socket_path=args.socket,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
