"""
GPIO I/O control via libgpiod v2 + sequential audio playback worker (PipeWire / PulseAudio / ALSA).
Gracefully supports non-Linux / mock environments for automated testing.
"""

from dataclasses import dataclass, field
from enum import Enum, auto
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

try:
    import gpiod  # type: ignore[import-not-found]
    from gpiod.line import Bias, Direction, Drive, Value  # type: ignore[import-not-found]

    HAS_GPIOD = True
except ImportError:
    gpiod = None  # type: ignore[assignment]
    Bias = Direction = Drive = Value = None  # type: ignore[assignment]
    HAS_GPIOD = False

from config import GateAppConfig, GpioInputConfig, GpioOutputConfig, config_manager

logger = logging.getLogger("vbram_log")


class LedMode(Enum):
    """Operating modes for the blue status LED."""

    NORMAL = auto()
    DOORBELL_WAITING = auto()
    OVERRIDE = auto()


@dataclass
class _HardwareState:
    gpio_lock: threading.Lock = field(default_factory=threading.Lock)
    gpio_request: Optional[Any] = None
    led_mode: LedMode = LedMode.NORMAL
    feedback_timer: Optional[threading.Timer] = None

    audio_queue: "queue.Queue[Tuple[str, ...]]" = field(
        default_factory=lambda: queue.Queue(maxsize=10)
    )
    audio_worker_lock: threading.Lock = field(default_factory=threading.Lock)
    audio_worker_started: bool = False


_state = _HardwareState()


# =====================================================================
# GPIO Lifecycle & Configuration Helpers
# =====================================================================

def _bias_map() -> Dict[str, Any]:
    """Maps string bias names from config to `gpiod.line.Bias` enum values."""
    if not HAS_GPIOD:
        return {}
    return {
        "pull_up": Bias.PULL_UP,
        "pull_down": Bias.PULL_DOWN,
        "disabled": Bias.DISABLED,
    }


def _make_input_settings(pin_cfg: GpioInputConfig) -> Any:
    """Builds `gpiod.LineSettings` for a digital input line (button or mailbox reed switch)."""
    return gpiod.LineSettings(
        direction=Direction.INPUT,
        bias=_bias_map()[pin_cfg.bias],
        active_low=pin_cfg.active_low,
    )


def _make_output_settings(pin_cfg: GpioOutputConfig, initial_active: bool = False) -> Any:
    """Builds `gpiod.LineSettings` for a push-pull output line (relay, LED, or buzzer)."""
    return gpiod.LineSettings(
        direction=Direction.OUTPUT,
        drive=Drive.PUSH_PULL,
        active_low=pin_cfg.active_low,
        output_value=Value.ACTIVE if initial_active else Value.INACTIVE,
    )


def _set_line_unlocked(pin_cfg: Optional[GpioOutputConfig], active: bool) -> None:
    """Drives a configured GPIO output line while caller already holds `_state.gpio_lock`."""
    req = _state.gpio_request
    if pin_cfg is None or req is None:
        return
    val = (Value.ACTIVE if active else Value.INACTIVE) if HAS_GPIOD else active
    req.set_value(pin_cfg.line, val)


def _cancel_feedback_timer_unlocked() -> None:
    """Cancels any pending auto-reset feedback timer while holding `_state.gpio_lock`."""
    if _state.feedback_timer is not None:
        _state.feedback_timer.cancel()
        _state.feedback_timer = None


def _schedule_reset_unlocked(delay_sec: float) -> None:
    """Schedules `_reset_after_feedback` to turn off relays/LEDs after `delay_sec`."""
    _cancel_feedback_timer_unlocked()
    timer = threading.Timer(delay_sec, _reset_after_feedback)
    timer.daemon = True
    timer.start()
    _state.feedback_timer = timer


def _open_gpio_lines_unlocked(cfg: GateAppConfig) -> None:
    """Requests all configured GPIO lines from the Linux character device via libgpiod v2."""
    if not HAS_GPIOD:
        logger.warning("libgpiod is not installed — GPIO operating in dry-run mode.")
        return

    gpio_cfg = cfg.gpio
    mb_cfg = cfg.mailbox

    line_config: Dict[int, Any] = {
        gpio_cfg.button.line: _make_input_settings(gpio_cfg.button),
        gpio_cfg.gate.line: _make_output_settings(gpio_cfg.gate, initial_active=False),
    }

    for out_pin in (
        gpio_cfg.led_red,
        gpio_cfg.led_blue,
        gpio_cfg.led_green,
        gpio_cfg.buzzer,
    ):
        if out_pin is not None:
            line_config[out_pin.line] = _make_output_settings(out_pin, initial_active=False)

    if mb_cfg.enabled:
        line_config[mb_cfg.sensor.line] = _make_input_settings(mb_cfg.sensor)
        if mb_cfg.led is not None:
            line_config[mb_cfg.led.line] = _make_output_settings(mb_cfg.led, initial_active=False)

    _state.gpio_request = gpiod.request_lines(
        gpio_cfg.chip_path,
        consumer=gpio_cfg.consumer_name,
        config=line_config,
    )
    logger.info(
        "Initialized GPIO (%s, lines: %s).",
        gpio_cfg.chip_path,
        sorted(line_config.keys()),
    )


def _release_gpio_unlocked(cfg: GateAppConfig) -> None:
    """Safely de-energizes all outputs and releases the libgpiod line request handle."""
    req = _state.gpio_request
    if req is None:
        return
    try:
        gpio_cfg = cfg.gpio
        for out_pin in (
            gpio_cfg.gate,
            gpio_cfg.led_green,
            gpio_cfg.led_red,
            gpio_cfg.led_blue,
            gpio_cfg.buzzer,
        ):
            _set_line_unlocked(out_pin, False)
        if cfg.mailbox.enabled:
            _set_line_unlocked(cfg.mailbox.led, False)
        req.release()
    except Exception as err:
        logger.error("Error releasing GPIO lines: %s", err)
    finally:
        _state.gpio_request = None


def init_gpio() -> None:
    """Initializes configured GPIO lines once in a thread-safe manner."""
    with _state.gpio_lock:
        if _state.gpio_request is None:
            _open_gpio_lines_unlocked(config_manager.settings)


def cleanup_gpio() -> None:
    """Cancels timers and releases all GPIO lines during shutdown."""
    with _state.gpio_lock:
        _cancel_feedback_timer_unlocked()
        _release_gpio_unlocked(config_manager.settings)


def handle_gpio_config_reload(old_cfg: GateAppConfig, new_cfg: GateAppConfig) -> None:
    """Re-requests kernel GPIO lines if pin assignments or mailbox hardware flags changed."""
    gpio_changed = old_cfg.gpio != new_cfg.gpio
    mailbox_hw_changed = (
        old_cfg.mailbox.enabled != new_cfg.mailbox.enabled
        or old_cfg.mailbox.sensor != new_cfg.mailbox.sensor
        or old_cfg.mailbox.led != new_cfg.mailbox.led
    )
    if not (gpio_changed or mailbox_hw_changed):
        return

    logger.info("GPIO configuration changed — re-initializing kernel lines...")
    with _state.gpio_lock:
        _cancel_feedback_timer_unlocked()
        _state.led_mode = LedMode.NORMAL
        _release_gpio_unlocked(old_cfg)
        _open_gpio_lines_unlocked(new_cfg)


def get_led_mode_name() -> str:
    """Returns the current blue status LED operating mode name."""
    with _state.gpio_lock:
        return _state.led_mode.name


# =====================================================================
# Status LEDs, Buzzer & Gate Relay Control
# =====================================================================

def update_status_led(now: float) -> None:
    """Drives the blue LED heartbeat blink (normal) or rapid pulse (doorbell waiting)."""
    with _state.gpio_lock:
        if _state.led_mode is LedMode.OVERRIDE:
            return
        if _state.led_mode is LedMode.DOORBELL_WAITING:
            should_turn_on = (int(now * 20) % 2) == 0
        else:
            should_turn_on = (now % 1.5) < 0.15

        _set_line_unlocked(config_manager.settings.gpio.led_blue, should_turn_on)


def _beep_pattern(count: int, on_sec: float = 0.15, off_sec: float = 0.15) -> None:
    """Pulses the GPIO buzzer `count` times synchronously (invoked on a worker thread)."""
    for i in range(count):
        with _state.gpio_lock:
            _set_line_unlocked(config_manager.settings.gpio.buzzer, True)
        time.sleep(on_sec)
        with _state.gpio_lock:
            _set_line_unlocked(config_manager.settings.gpio.buzzer, False)
        if i < count - 1:
            time.sleep(off_sec)


def trigger_buzzer_beeps(count: int = 2, on_sec: float = 0.15, off_sec: float = 0.15) -> None:
    """Starts a non-blocking beep sequence on the optional GPIO buzzer."""
    if config_manager.settings.gpio.buzzer is None:
        return
    threading.Thread(
        target=_beep_pattern,
        args=(max(1, count), on_sec, off_sec),
        daemon=True,
    ).start()


def _reset_after_feedback() -> None:
    """Resets gate relay, buzzer, and indicator LEDs back to idle NORMAL state."""
    gpio_cfg = config_manager.settings.gpio
    with _state.gpio_lock:
        _set_line_unlocked(gpio_cfg.gate, False)
        _set_line_unlocked(gpio_cfg.led_green, False)
        _set_line_unlocked(gpio_cfg.led_red, False)
        _set_line_unlocked(gpio_cfg.buzzer, False)
        _set_line_unlocked(gpio_cfg.led_blue, False)
        _state.feedback_timer = None
        _state.led_mode = LedMode.NORMAL


def signal_doorbell_pressed() -> None:
    """Activates waiting LED animation, buzzer chime, and doorbell WAV feedback after a ring."""
    cfg = config_manager.settings
    with _state.gpio_lock:
        _set_line_unlocked(cfg.gpio.led_red, False)
        _state.led_mode = LedMode.DOORBELL_WAITING
        _schedule_reset_unlocked(cfg.doorbell_feedback_sec)

    if cfg.gpio.buzzer is not None:
        trigger_buzzer_beeps(count=1, on_sec=0.25, off_sec=0.0)

    doorbell_wav = cfg.sounds.doorbell or cfg.sounds.confirm
    play_audio_sequence(cfg.sounds.silence, doorbell_wav)


def signal_doorbell_failed() -> None:
    """Shows red error LED, double beep, and rejection WAV if Centrala cannot be reached."""
    cfg = config_manager.settings
    with _state.gpio_lock:
        _state.led_mode = LedMode.OVERRIDE
        _set_line_unlocked(cfg.gpio.led_blue, False)
        _set_line_unlocked(cfg.gpio.led_red, True)
        _schedule_reset_unlocked(2.0)

    if cfg.gpio.buzzer is not None:
        trigger_buzzer_beeps(count=2, on_sec=0.12, off_sec=0.12)

    play_audio_sequence(cfg.sounds.silence, cfg.sounds.reject)


def cancel_doorbell_waiting() -> None:
    """Returns the blue LED from DOORBELL_WAITING to normal heartbeat when ringing ends."""
    with _state.gpio_lock:
        if _state.led_mode is LedMode.DOORBELL_WAITING:
            _cancel_feedback_timer_unlocked()
            _state.led_mode = LedMode.NORMAL


def set_rfid_waiting_state() -> None:
    """Lights solid blue LED while an RFID card tag is being verified with `auth_server`."""
    gpio_cfg = config_manager.settings.gpio
    with _state.gpio_lock:
        _cancel_feedback_timer_unlocked()
        _state.led_mode = LedMode.OVERRIDE
        _set_line_unlocked(gpio_cfg.led_blue, True)
        _set_line_unlocked(gpio_cfg.led_red, False)
        _set_line_unlocked(gpio_cfg.led_green, False)


def open_gate(duration_override: Optional[float] = None, play_sound: bool = True) -> None:
    """Energizes the gate lock relay, plays confirmation WAVs, and resets after hold time."""
    cfg = config_manager.settings
    hold_sec = duration_override if duration_override and duration_override > 0 else cfg.gate_hold_time_sec
    with _state.gpio_lock:
        _state.led_mode = LedMode.OVERRIDE
        _set_line_unlocked(cfg.gpio.gate, True)
        _set_line_unlocked(cfg.gpio.led_green, True)
        _set_line_unlocked(cfg.gpio.led_blue, True)
        _schedule_reset_unlocked(hold_sec)

    if play_sound:
        play_audio_sequence(cfg.sounds.silence, cfg.sounds.confirm, cfg.sounds.gate_open)


def signal_rfid_accepted() -> None:
    """Unlocks the gate relay with green LED, buzzer, and confirmation audio for an accepted RFID tag."""
    cfg = config_manager.settings
    with _state.gpio_lock:
        _state.led_mode = LedMode.OVERRIDE
        _set_line_unlocked(cfg.gpio.led_blue, True)
        _set_line_unlocked(cfg.gpio.led_green, True)
        _set_line_unlocked(cfg.gpio.gate, True)
        _set_line_unlocked(cfg.gpio.buzzer, True)
        _schedule_reset_unlocked(cfg.gate_hold_time_sec)

    play_audio_sequence(cfg.sounds.silence, cfg.sounds.confirm, cfg.sounds.gate_open)


def signal_rfid_rejected() -> None:
    """Indicates an unauthorized RFID tag with red LED, triple beep, and rejection audio."""
    cfg = config_manager.settings
    with _state.gpio_lock:
        _state.led_mode = LedMode.OVERRIDE
        _set_line_unlocked(cfg.gpio.led_blue, True)
        _set_line_unlocked(cfg.gpio.led_red, True)
        _schedule_reset_unlocked(cfg.gate_hold_time_sec)

    if cfg.gpio.buzzer is not None:
        trigger_buzzer_beeps(count=3, on_sec=0.15, off_sec=0.15)

    play_audio_sequence(cfg.sounds.silence, cfg.sounds.reject)


def set_diagnostic_led_pattern(mode: str, duration_sec: float = 3.0) -> None:
    """Diagnostic helper for `gate-ctl test leds`."""
    cfg = config_manager.settings
    with _state.gpio_lock:
        _cancel_feedback_timer_unlocked()
        if mode == "waiting":
            _state.led_mode = LedMode.DOORBELL_WAITING
            _schedule_reset_unlocked(duration_sec)
        elif mode == "rfid-ok":
            _state.led_mode = LedMode.OVERRIDE
            _set_line_unlocked(cfg.gpio.led_blue, True)
            _set_line_unlocked(cfg.gpio.led_green, True)
            _set_line_unlocked(cfg.gpio.led_red, False)
            _schedule_reset_unlocked(duration_sec)
        elif mode == "rfid-fail":
            _state.led_mode = LedMode.OVERRIDE
            _set_line_unlocked(cfg.gpio.led_blue, True)
            _set_line_unlocked(cfg.gpio.led_red, True)
            _set_line_unlocked(cfg.gpio.led_green, False)
            _schedule_reset_unlocked(duration_sec)
        else:
            _reset_after_feedback()


# =====================================================================
# Inputs & Mailbox
# =====================================================================

def read_button_state() -> str:
    """Reads the physical doorbell GPIO button and returns `'1'` when pressed or `'0'` otherwise."""
    with _state.gpio_lock:
        req = _state.gpio_request
        if req is None:
            return "0"
        try:
            val = req.get_value(config_manager.settings.gpio.button.line)
            active_val = Value.ACTIVE if HAS_GPIOD else True
            return "1" if val == active_val else "0"
        except Exception as err:
            logger.error("Error reading doorbell button GPIO: %s", err)
            return "0"


def read_mailbox_sensor() -> bool:
    """Returns `True` when the optional mailbox reed/optical sensor reports mail present."""
    mb_cfg = config_manager.settings.mailbox
    if not mb_cfg.enabled:
        return False
    with _state.gpio_lock:
        req = _state.gpio_request
        if req is None:
            return False
        try:
            val = req.get_value(mb_cfg.sensor.line)
            active_val = Value.ACTIVE if HAS_GPIOD else True
            return bool(val == active_val)
        except Exception as err:
            logger.error("Error reading mailbox sensor GPIO: %s", err)
            return False


def set_mailbox_led(has_mail: bool) -> None:
    """Turns the optional local mailbox indicator LED on or off."""
    mb_cfg = config_manager.settings.mailbox
    if not mb_cfg.enabled:
        return
    with _state.gpio_lock:
        _set_line_unlocked(mb_cfg.led, has_mail)


# =====================================================================
# Sequential Audio Playback Queue (PipeWire / PulseAudio / ALSA)
# =====================================================================

def resolve_audio_player_command(sound_file: str) -> List[str]:
    """
    Prefers PipeWire (`pw-play`) or PulseAudio (`paplay`) so local WAV prompts mix cleanly
    with active WebRTC audio streams without locking the underlying ALSA device;
    falls back to `aplay -q` on pure ALSA systems.
    """
    sink = config_manager.settings.media.audio_output_device
    pw_play = shutil.which("pw-play")
    if pw_play:
        cmd = [pw_play]
        if sink:
            cmd.extend(["--target", sink])
        cmd.append(sound_file)
        return cmd

    paplay = shutil.which("paplay")
    if paplay:
        cmd = [paplay]
        if sink:
            cmd.extend(["--device", sink])
        cmd.append(sound_file)
        return cmd

    aplay = shutil.which("aplay") or "/usr/bin/aplay"
    return [aplay, "-q", sound_file]


def _audio_worker() -> None:
    """Background consumer playing queued WAV prompt sequences one at a time."""
    while True:
        sound_files = _state.audio_queue.get()
        try:
            for sound_file in sound_files:
                if not os.path.isfile(sound_file):
                    logger.warning("Audio file does not exist, skipping: '%s'", sound_file)
                    continue
                cmd = resolve_audio_player_command(sound_file)
                result = subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    check=False,
                )
                if result.returncode != 0 and cmd[0].endswith(("pw-play", "paplay")):
                    # Jeśli wirtualny sink AEC nie jest aktywny, ponawiamy na domyślnym wyjściu
                    fallback = [cmd[0], sound_file]
                    result = subprocess.run(
                        fallback,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.PIPE,
                        text=True,
                        check=False,
                    )
                if result.returncode != 0:
                    err_msg = (result.stderr or "").strip()
                    logger.warning(
                        "Audio player error (code %s) for '%s': %s",
                        result.returncode,
                        sound_file,
                        err_msg,
                    )
        except Exception as err:
            logger.error("Error in audio worker thread: %s", err)
        finally:
            _state.audio_queue.task_done()


def _ensure_audio_worker() -> None:
    """Lazily spawns the single background audio playback worker thread."""
    if _state.audio_worker_started:
        return
    with _state.audio_worker_lock:
        if not _state.audio_worker_started:
            threading.Thread(
                target=_audio_worker,
                name="AudioWorkerThread",
                daemon=True,
            ).start()
            _state.audio_worker_started = True


def play_audio_sequence(*sound_files: str) -> None:
    """Enqueues a sequence of WAV file paths for non-blocking sequential playback."""
    files = tuple(f for f in sound_files if f)
    if not files:
        return
    _ensure_audio_worker()
    try:
        _state.audio_queue.put_nowait(files)
    except queue.Full:
        logger.warning("Audio playback queue is full — skipped sequence.")


def play_named_sound(sound_key: str) -> bool:
    """Plays a configured sound by logical name (`confirm`, `reject`, `gate_open`, `doorbell`, `transfer`)."""
    sounds = config_manager.settings.sounds
    mapping: Dict[str, Optional[str]] = {
        "confirm": sounds.confirm,
        "reject": sounds.reject,
        "gate_open": sounds.gate_open,
        "doorbell": sounds.doorbell or sounds.confirm,
        "transfer": (
            sounds.transfer
            if (sounds.transfer and os.path.isfile(sounds.transfer))
            else sounds.confirm
        ),
    }
    chosen = mapping.get(sound_key)
    if not chosen:
        logger.warning("Unknown sound_key requested: '%s'", sound_key)
        return False
    play_audio_sequence(sounds.silence, chosen)
    return True
