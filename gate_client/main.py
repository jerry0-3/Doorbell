#!/usr/bin/env python3
"""
Main entry point for the Doorbell gate hardware agent (`gate_client`).
Starts:
  1. Persistent WebSocket control connection to DoorbellCentral (`central_client`).
  2. Local Unix Domain Socket server (`control_server`) for SSH self-tests via `gate-ctl`.
  3. Shared UART reader (`rfid_reader`) handling multi-button intercom codes and RFID cards.
  4. Optional mailbox sensor monitor (`mailbox_monitor` -> reports to DoorbellCentral).
  5. Physical doorbell button & status LED loop (`doorbell_loop`).
"""

import atexit
import logging
import os
from pathlib import Path
import signal
import sys
import threading

import psutil

THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parent
for p in (str(THIS_DIR), str(REPO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from central_client import central_client  # noqa: E402
from config import config_manager  # noqa: E402
from control_server import LocalControlServer  # noqa: E402
from doorbell_loop import run_doorbell_controller  # noqa: E402
from hardware import cleanup_gpio, handle_gpio_config_reload, init_gpio  # noqa: E402
from mailbox_monitor import run_mailbox_monitor_loop  # noqa: E402
from media_bridge import media_bridge  # noqa: E402
from rfid_reader import run_rfid_reader_loop  # noqa: E402

log_path = Path(config_manager.settings.app_log_path)
try:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        format="%(asctime)-15s %(levelname)s: %(message)s",
        filename=str(log_path),
        level=logging.INFO,
    )
except OSError:
    logging.basicConfig(
        format="%(asctime)-15s %(levelname)s: %(message)s",
        level=logging.INFO,
    )

logger = logging.getLogger("vbram_log")
_control_srv: LocalControlServer | None = None


def is_already_running(script_name: str) -> bool:
    """Checks running OS processes to ensure only one instance of `gate_client` runs at a time."""
    current_pid = os.getpid()
    for proc in psutil.process_iter(["name", "cmdline", "pid"]):
        try:
            cmdline = proc.info.get("cmdline") or []
            if len(cmdline) > 1 and script_name in cmdline[1] and proc.info["pid"] != current_pid:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


def cleanup() -> None:
    """Gracefully shuts down IPC sockets, WebSocket client, LiveKit media, and GPIO lines."""
    logger.info("Shutting down gate_client — releasing media, sockets, and GPIO...")
    if _control_srv is not None:
        _control_srv.stop()
    central_client.stop()
    media_bridge.leave_call()
    cleanup_gpio()
    logging.shutdown()


def signal_handler(_signum, _frame) -> None:
    """Translates SIGINT/SIGTERM into a clean exit so `atexit` cleanup hooks run."""
    sys.exit(0)


def main() -> None:
    """Initializes hardware and launches all background controller threads."""
    global _control_srv

    if is_already_running(os.path.basename(__file__)):
        print("Another instance of gate_client is already running. Exiting.")
        sys.exit(1)

    atexit.register(cleanup)
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    init_gpio()
    config_manager.register_reload_callback(handle_gpio_config_reload)

    # 1. Połączenie sterujące WebSocket do Centrali
    central_client.start_background()

    # 2. Lokalne gniazdo Unix dla narzędzia diagnostycznego SSH `gate-ctl`
    _control_srv = LocalControlServer()
    _control_srv.start_background()

    # 3. Wątek czytnika kart RFID (niezależny protokół TCP AES-256-GCM z auth_server)
    threading.Thread(
        target=run_rfid_reader_loop,
        name="RFIDReaderThread",
        daemon=True,
    ).start()

    # 4. Wątek monitora skrzynki na listy (wysyłka stanu do Centrali)
    threading.Thread(
        target=run_mailbox_monitor_loop,
        args=(central_client.report_mailbox_state,),
        name="MailboxThread",
        daemon=True,
    ).start()

    logger.info(
        "All gate_client modules started (gate_id='%s', central='%s').",
        config_manager.settings.central.gate_id,
        config_manager.settings.central.effective_base_url,
    )

    # 5. Pętla główna przycisku dzwonka i diody statusu
    run_doorbell_controller(central_client)


if __name__ == "__main__":
    main()
