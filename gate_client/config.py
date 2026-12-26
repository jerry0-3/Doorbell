"""
Pydantic v2 configuration models for gate_client with mtime/size hot-reload.
"""

import logging
from pathlib import Path
import sys
import threading
import time
from typing import Callable, Dict, List, Literal, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Upewniamy się, że katalog główny repozytorium (zawierający pakiet common/) jest w sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from common.config_loader import load_config  # noqa: E402

logger = logging.getLogger("vbram_log")


class CentralServerConfig(BaseModel):
    """Configuration for connecting the gate agent to DoorbellCentral in LAN."""

    model_config = ConfigDict(extra="ignore")

    gate_id: str = Field(default="przod", min_length=2, max_length=32)
    base_url: str = "http://10.47.34.46:8000"
    ws_url: Optional[str] = None
    shared_secret: str = "CHANGE_ME_FROM_ADMIN_PANEL"
    request_timeout_sec: float = Field(default=4.0, gt=0.0)
    reconnect_min_sec: float = Field(default=1.0, gt=0.0)
    reconnect_max_sec: float = Field(default=15.0, gt=0.0)
    ping_interval_sec: float = Field(default=20.0, gt=1.0)

    @property
    def effective_base_url(self) -> str:
        """Returns the DoorbellCentral HTTP base URL without a trailing slash."""
        return self.base_url.rstrip("/")

    @property
    def effective_ws_url(self) -> str:
        """Resolves the gate WebSocket endpoint URL from `ws_url` or by converting `base_url`."""
        if self.ws_url:
            return self.ws_url.rstrip("/")
        base = self.effective_base_url
        if base.startswith("https://"):
            ws_base = "wss://" + base[len("https://") :]
        elif base.startswith("http://"):
            ws_base = "ws://" + base[len("http://") :]
        else:
            ws_base = f"ws://{base}"
        return f"{ws_base}/internal/gates/{self.gate_id}/ws"


class MediaConfig(BaseModel):
    """USB camera snapshot & LiveKit WebRTC audio/video stream settings."""

    model_config = ConfigDict(extra="ignore")

    camera_enabled: bool = True
    camera_device: str = "/dev/video0"
    width: int = Field(default=640, ge=160, le=1920)
    height: int = Field(default=480, ge=120, le=1080)
    fps: int = Field(default=15, ge=5, le=60)
    max_video_bitrate_bps: int = Field(default=450_000, ge=100_000, le=4_000_000)
    jpeg_quality: int = Field(default=80, ge=30, le=98)
    warmup_frames: int = Field(default=2, ge=0, le=10)
    empty_room_timeout_sec: float = Field(default=30.0, ge=5.0, le=300.0)
    max_call_duration_sec: float = Field(default=600.0, ge=30.0, le=3600.0)

    audio_enabled: bool = True
    audio_sample_rate: int = Field(default=48000, ge=8000, le=48000)
    audio_channels: int = Field(default=1, ge=1, le=2)
    # Wirtualne urządzenia PipeWire z modułem echo-cancel (fallback na domyślne ALSA/PipeWire)
    audio_input_device: Optional[str] = "doorbell_aec_source"
    audio_output_device: Optional[str] = "doorbell_aec_sink"


class GpioOutputConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    line: int = Field(ge=0)
    active_low: bool = False


class GpioInputConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    line: int = Field(ge=0)
    active_low: bool = True
    bias: Literal["pull_up", "pull_down", "disabled"] = "pull_up"


class GpioConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    chip_path: str
    consumer_name: str
    button: GpioInputConfig
    led_red: Optional[GpioOutputConfig] = None
    led_blue: Optional[GpioOutputConfig] = None
    gate: GpioOutputConfig
    led_green: Optional[GpioOutputConfig] = None
    buzzer: Optional[GpioOutputConfig] = None


class SoundsConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    silence: str
    confirm: str
    reject: str
    gate_open: str
    doorbell: Optional[str] = None
    transfer: Optional[str] = None


def _normalize_serial_hex_code(raw: str) -> str:
    """Normalizes a 12-character ASCII HEX code (allows optional inline comment after space/dash)."""
    part = raw.strip().split(None, 1)[0].split("-", 1)[0].strip().upper()
    if not part:
        raise ValueError("Serial button HEX code cannot be empty")
    int(part, 16)
    if len(part) > 12:
        raise ValueError(f"Serial button HEX code '{part}' exceeds 12 hex characters")
    return part.zfill(12)


class SerialButtonTargetConfig(BaseModel):
    """Single targeted intercom button code read from the shared UART serial port."""

    model_config = ConfigDict(extra="ignore")

    code: str
    target_id: str = Field(pattern=r"^[a-z0-9_-]{1,32}$")
    comment: str = ""

    @model_validator(mode="after")
    def validate_and_normalize(self) -> "SerialButtonTargetConfig":
        if self.target_id == "all":
            raise ValueError("target_id 'all' is reserved for serial_buttons.all_code")
        raw = self.code.strip()
        # Pozwalamy na zapis "000000000001 - Pierwsze piętro" jeśli pole comment jest puste
        if not self.comment and (" " in raw or "-" in raw):
            pieces = raw.replace("-", " ", 1).split(None, 1)
            if len(pieces) == 2:
                self.comment = pieces[1].lstrip("-# ").strip()
        self.code = _normalize_serial_hex_code(raw)
        return self


class SerialButtonsConfig(BaseModel):
    """
    Multi-button intercom definitions sharing the UART serial port with the RFID reader:
      - `all_code`: triggers a general ring to all recipients (identical to GPIO pin 13 button)
      - `targets`: list of targeted button codes with comments (e.g. first floor, second floor)
      - any other 12-HEX code received on UART is forwarded to `auth_server` as an RFID card.
    """

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    cooldown_sec: float = Field(default=2.0, gt=0.0)
    all_code: Optional[str] = None
    all_comment: str = "Wszyscy (przycisk ogólny)"
    targets: List[SerialButtonTargetConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_unique_codes(self) -> "SerialButtonsConfig":
        seen: Dict[str, str] = {}
        if self.all_code is not None:
            cleaned = self.all_code.strip()
            if not cleaned:
                self.all_code = None
            else:
                self.all_code = _normalize_serial_hex_code(cleaned)
                seen[self.all_code] = "serial_buttons.all_code"

        for idx, t in enumerate(self.targets):
            if t.code in seen:
                raise ValueError(
                    f"Duplicate serial button code '{t.code}' between '{seen[t.code]}' "
                    f"and 'serial_buttons.targets[{idx}] ({t.target_id})'!"
                )
            seen[t.code] = f"serial_buttons.targets[{idx}] ({t.target_id})"
        return self


class RfidConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    serial_port: str
    baudrate: int = 9600
    auth_server_ip: str
    auth_server_port: int = Field(ge=1, le=65535)
    socket_timeout_sec: float = 4.0
    max_time_drift_sec: float = 12.0
    aes_key_pem_path: str


class MailboxConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    sensor: GpioInputConfig = GpioInputConfig(line=19, active_low=True, bias="pull_up")
    led: Optional[GpioOutputConfig] = GpioOutputConfig(line=20, active_low=True)
    debounce_sec: float = Field(default=2.0, gt=0.0)


class GateAppConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    app_log_path: str
    control_socket_path: str = "/run/doorbell/gate-ctl.sock"
    gate_hold_time_sec: float = Field(gt=0.0)
    doorbell_feedback_sec: float = Field(default=20.0, gt=0.0)
    central: CentralServerConfig = Field(default_factory=CentralServerConfig)
    media: MediaConfig = Field(default_factory=MediaConfig)
    gpio: GpioConfig
    sounds: SoundsConfig
    rfid: RfidConfig
    serial_buttons: SerialButtonsConfig = Field(default_factory=SerialButtonsConfig)
    mailbox: MailboxConfig = Field(default_factory=MailboxConfig)

    @model_validator(mode="after")
    def validate_unique_gpio_lines(self) -> "GateAppConfig":
        """Prevents accidental assignment of the same GPIO line to multiple functions."""
        assigned: Dict[int, str] = {}

        candidates: List[Tuple[str, Optional[BaseModel]]] = [
            ("gpio.button", self.gpio.button),
            ("gpio.led_red", self.gpio.led_red),
            ("gpio.led_blue", self.gpio.led_blue),
            ("gpio.gate", self.gpio.gate),
            ("gpio.led_green", self.gpio.led_green),
            ("gpio.buzzer", self.gpio.buzzer),
        ]
        if self.mailbox.enabled:
            candidates.append(("mailbox.sensor", self.mailbox.sensor))
            candidates.append(("mailbox.led", self.mailbox.led))

        for name, pin_cfg in candidates:
            if pin_cfg is None:
                continue
            line_num = pin_cfg.line  # type: ignore[attr-defined]
            if line_num in assigned:
                raise ValueError(
                    f"GPIO line collision! Line {line_num} is assigned to both "
                    f"'{assigned[line_num]}' and '{name}'. Set null if shared in hardware."
                )
            assigned[line_num] = name

        return self


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CFG_PATH = BASE_DIR / "config.default.json"
LOCAL_CFG_PATH = BASE_DIR / "config.local.json"

ReloadCallback = Callable[[GateAppConfig, GateAppConfig], None]


def _get_files_signature(
    default_path: Path = DEFAULT_CFG_PATH, local_path: Path = LOCAL_CFG_PATH
) -> Tuple[Tuple[float, int], Tuple[float, int]]:
    """Returns `(mtime, size)` tuples for default and local config files to detect edits cheaply."""
    def _stat_pair(path: Path) -> Tuple[float, int]:
        if not path.exists():
            return 0.0, 0
        st = path.stat()
        return st.st_mtime, st.st_size

    return _stat_pair(default_path), _stat_pair(local_path)


class HotReloadGateConfigManager:
    """Manages gate configuration in memory with lightweight mtime+size hot-reloading."""

    def __init__(
        self,
        check_interval_sec: float = 2.0,
        default_path: Path = DEFAULT_CFG_PATH,
        local_path: Path = LOCAL_CFG_PATH,
    ) -> None:
        self._lock = threading.Lock()
        self._check_interval_sec = check_interval_sec
        self._default_path = default_path
        self._local_path = local_path
        self._last_check_time: float = 0.0
        self._callbacks: List[ReloadCallback] = []
        self._settings: GateAppConfig = load_config(
            GateAppConfig, self._default_path, self._local_path
        )
        self._file_signature = _get_files_signature(self._default_path, self._local_path)

    @property
    def settings(self) -> GateAppConfig:
        """Returns the currently active validated `GateAppConfig` snapshot."""
        return self._settings

    def register_reload_callback(self, callback: ReloadCallback) -> None:
        """Registers a listener invoked with `(old_cfg, new_cfg)` after a hot-reload."""
        with self._lock:
            self._callbacks.append(callback)

    def check_and_reload(self, force: bool = False) -> bool:
        """Polls config file signatures and atomically reloads settings if modified."""
        now = time.monotonic()
        if not force and (now - self._last_check_time) < self._check_interval_sec:
            return False

        self._last_check_time = now
        current_sig = _get_files_signature(self._default_path, self._local_path)
        if current_sig == self._file_signature:
            return False

        with self._lock:
            current_sig = _get_files_signature(self._default_path, self._local_path)
            if current_sig == self._file_signature:
                return False

            try:
                new_cfg = load_config(GateAppConfig, self._default_path, self._local_path)
            except Exception as err:
                logger.error(
                    "Configuration validation error during hot-reload (keeping previous state): %s",
                    err,
                )
                self._file_signature = current_sig
                return False

            old_cfg = self._settings
            self._settings = new_cfg
            self._file_signature = current_sig
            callbacks = list(self._callbacks)

        logger.info("Gate configuration hot-reloaded successfully.")

        if old_cfg.rfid.serial_port != new_cfg.rfid.serial_port:
            logger.warning("Changing RFID serial_port requires restarting the service.")

        for cb in callbacks:
            try:
                cb(old_cfg, new_cfg)
            except Exception as err:
                logger.error("Error in hot-reload callback: %s", err)

        return True


config_manager = HotReloadGateConfigManager(check_interval_sec=2.0)
