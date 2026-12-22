"""
Optional mailbox sensor monitor.
Detects both EMPTY -> FULL and FULL -> EMPTY transitions, drives the local mailbox LED,
and reports state changes to DoorbellCentral so phones receive/clear notifications
and display live mail status on the Android HomeScreen.
"""

import logging
import threading
import time
from typing import Callable, Optional

from config import config_manager
from hardware import read_mailbox_sensor, set_mailbox_led

logger = logging.getLogger("vbram_log")

_mailbox_lock = threading.Lock()
_confirmed_has_mail: Optional[bool] = None


def get_current_mailbox_state() -> Optional[bool]:
    """Returns current debounced mailbox state (or None if mailbox is disabled)."""
    if not config_manager.settings.mailbox.enabled:
        return None
    with _mailbox_lock:
        return _confirmed_has_mail


def run_mailbox_monitor_loop(
    on_state_change: Callable[[bool], bool],
    stop_event: Optional[threading.Event] = None,
    poll_interval: float = 0.25,
) -> None:
    """Polls the mailbox GPIO sensor with software debouncing and reports transitions."""
    global _confirmed_has_mail

    mb_cfg = config_manager.settings.mailbox
    if not mb_cfg.enabled:
        logger.info("Mailbox monitor is disabled in configuration — skipping thread.")
        return

    led_line_str = str(mb_cfg.led.line) if mb_cfg.led is not None else "disabled"
    logger.info(
        "Started mailbox monitor (sensor GPIO=%s, LED GPIO=%s).",
        mb_cfg.sensor.line,
        led_line_str,
    )

    initial_state = read_mailbox_sensor()
    with _mailbox_lock:
        _confirmed_has_mail = initial_state
    set_mailbox_led(initial_state)
    on_state_change(initial_state)

    candidate_state = initial_state
    state_change_timestamp = time.monotonic()

    while stop_event is None or not stop_event.is_set():
        current_reading = read_mailbox_sensor()
        now = time.monotonic()

        if current_reading != candidate_state:
            candidate_state = current_reading
            state_change_timestamp = now
        elif (now - state_change_timestamp) >= config_manager.settings.mailbox.debounce_sec:
            with _mailbox_lock:
                changed = candidate_state != _confirmed_has_mail
                if changed:
                    _confirmed_has_mail = candidate_state

            if changed:
                set_mailbox_led(candidate_state)
                if candidate_state:
                    logger.info("New mail detected in mailbox! Reporting to Centrala.")
                else:
                    logger.info("Mailbox emptied. Turning off LED and clearing status in Centrala.")
                on_state_change(candidate_state)

        time.sleep(poll_interval)
