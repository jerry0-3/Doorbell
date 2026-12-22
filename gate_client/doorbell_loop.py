"""
Main physical doorbell button polling & status LED loop (60ms debounce + latch).
"""

import logging
import threading
import time
from typing import Optional

from central_client import CentralClient, central_client
from config import config_manager
from hardware import (
    read_button_state,
    signal_doorbell_failed,
    signal_doorbell_pressed,
    update_status_led,
)

logger = logging.getLogger("vbram_log")


def run_doorbell_controller(
    client: CentralClient = central_client,
    stop_event: Optional[threading.Event] = None,
) -> None:
    """
    Monitors physical GPIO doorbell button with software debouncing (~60 ms)
    and latch protection so holding the button down sends exactly one RING event.
    """
    previous_button_state = "0"
    is_button_latched = False
    last_loop_time = time.monotonic()

    while stop_event is None or not stop_event.is_set():
        config_manager.check_and_reload()

        current_button_state = read_button_state()

        if current_button_state == "1" and previous_button_state == "1":
            if not is_button_latched:
                logger.info("Physical doorbell button pressed.")
                if client.send_ring(include_snapshot=True):
                    signal_doorbell_pressed()
                else:
                    signal_doorbell_failed()
                is_button_latched = True

        elif current_button_state == "0" and previous_button_state == "0":
            if is_button_latched:
                logger.info("Physical doorbell button released.")
                is_button_latched = False

        while (last_loop_time + 0.06) > time.monotonic():
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(0.015)
        last_loop_time = time.monotonic()

        update_status_led(time.time())
        previous_button_state = current_button_state
