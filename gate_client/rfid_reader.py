"""
Shared UART serial port reader handling:
  1. Multi-button doorbell codes (`serial_buttons.all_code` and `serial_buttons.targets`)
     -> triggers general or targeted doorbell rings on DoorbellCentral.
  2. All other 12-HEX codes
     -> verified as RFID access cards via encrypted TCP AES-256-GCM with `auth_server`
        (100% compatible with the existing 32-bit ARM `auth_server`).
"""

from collections import deque
from datetime import datetime
import logging
import secrets
import socket
import threading
import time
from typing import Any, Deque, Dict, List, Literal, Optional, Tuple

import serial

from central_client import CentralClient, central_client
from common.crypto import (
    ACCESS_GRANTED_CODE,
    AESCipher,
    ENCRYPTED_PACKET_SIZE,
    parse_and_validate_frame,
)
from config import GateAppConfig, SerialButtonTargetConfig, config_manager
from hardware import (
    set_rfid_waiting_state,
    signal_doorbell_failed,
    signal_doorbell_pressed,
    signal_rfid_accepted,
    signal_rfid_rejected,
)
from media_bridge import media_bridge

logger = logging.getLogger("vbram_log")

STX_BYTE = 0x02
ETX_BYTE = 0x03
RFID_FRAME_LENGTH = 14

SerialActionKind = Literal["ring_all", "ring_target", "rfid", "ignore"]

_recent_reads_lock = threading.Lock()
_recent_reads: Deque[Dict[str, Any]] = deque(maxlen=25)


def get_recent_rfid_reads() -> List[Dict[str, Any]]:
    """Returns a copy of the bounded ring buffer of recent UART button and RFID events."""
    with _recent_reads_lock:
        return list(_recent_reads)


def _record_serial_event(
    tag_hex: str,
    *,
    kind: str,
    granted: Optional[bool] = None,
    target_id: Optional[str] = None,
) -> None:
    """Appends a timestamped UART event to the in-memory diagnostic ring buffer."""
    with _recent_reads_lock:
        _recent_reads.append(
            {
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "tag_hex": tag_hex,
                "kind": kind,
                "target_id": target_id,
                "granted": granted,
            }
        )


def extract_tag_from_frame(raw_frame: bytes) -> Optional[str]:
    """Validates a 14-byte UART frame (0x02 + 12 ASCII HEX chars + 0x03)."""
    if len(raw_frame) < RFID_FRAME_LENGTH:
        return None

    start_idx = raw_frame.find(bytes([STX_BYTE]))
    if start_idx == -1 or len(raw_frame) < start_idx + RFID_FRAME_LENGTH:
        return None

    frame = raw_frame[start_idx : start_idx + RFID_FRAME_LENGTH]
    if frame[0] != STX_BYTE or frame[13] != ETX_BYTE:
        return None

    try:
        tag_hex = frame[1:13].decode("ascii").upper()
        int(tag_hex, 16)
        return tag_hex
    except ValueError:
        return None


def classify_serial_code(
    code_hex: str, cfg: GateAppConfig
) -> Tuple[SerialActionKind, Optional[SerialButtonTargetConfig]]:
    """
    Checks whether a 12-HEX serial code matches a configured intercom button
    (`ring_all` or `ring_target`) before falling back to `rfid` (`auth_server`).
    """
    normalized = code_hex.strip().upper().zfill(12)
    sb = cfg.serial_buttons

    if sb.enabled:
        if sb.all_code and normalized == sb.all_code:
            return "ring_all", None
        for target in sb.targets:
            if normalized == target.code:
                return "ring_target", target

    if cfg.rfid.enabled:
        return "rfid", None

    return "ignore", None


def verify_tag_with_server(tag_hex: str, cipher: Optional[AESCipher] = None) -> bool:
    """Sends an AES-256-GCM encrypted tag query to `auth_server` and checks the verdict."""
    rfid_cfg = config_manager.settings.rfid
    clean_tag = tag_hex.strip().upper().zfill(12)
    int(clean_tag, 16)

    if cipher is None:
        cipher = AESCipher.from_pem_file(rfid_cfg.aes_key_pem_path)

    seed_hex = f"{secrets.randbits(24):08X}"
    timestamp_str = datetime.now().strftime("%Y%m%d%H%M%S")

    plaintext = f"{seed_hex}{clean_tag}{timestamp_str}"
    encrypted_request = cipher.encrypt_payload(plaintext)

    try:
        with socket.create_connection(
            (rfid_cfg.auth_server_ip, rfid_cfg.auth_server_port),
            timeout=rfid_cfg.socket_timeout_sec,
        ) as sock:
            sock.sendall(encrypted_request)
            response_bytes = sock.recv(1024)
    except OSError as err:
        logger.error("Error connecting to RFID auth_server (%s): %s", rfid_cfg.auth_server_ip, err)
        return False

    if len(response_bytes) != ENCRYPTED_PACKET_SIZE:
        logger.warning("Unexpected response length from auth_server (%d B).", len(response_bytes))
        return False

    decrypted_response = cipher.decrypt_payload(response_bytes)
    if not decrypted_response:
        logger.warning("Failed decrypting auth_server response (check .pem key).")
        return False

    parsed = parse_and_validate_frame(
        decrypted_response,
        max_time_drift_sec=rfid_cfg.max_time_drift_sec,
    )
    if not parsed:
        logger.warning("Rejected auth_server response: clock drift exceeded or bad frame.")
        return False

    resp_seed, status_code = parsed
    if resp_seed != seed_hex:
        logger.warning("Rejected auth_server response: mismatched seed.")
        return False

    return status_code == ACCESS_GRANTED_CODE


def dispatch_serial_code(
    tag_hex: str,
    *,
    cipher: Optional[AESCipher],
    client: CentralClient = central_client,
) -> SerialActionKind:
    """Routes a decoded 12-HEX UART frame either to DoorbellCentral (button ring) or `auth_server` (RFID)."""
    cfg = config_manager.settings
    kind, target = classify_serial_code(tag_hex, cfg)

    if kind == "ring_all":
        logger.info(
            "Serial doorbell button pressed: ALL (%s) [code=%s]",
            cfg.serial_buttons.all_comment,
            tag_hex,
        )
        res = client.send_ring(
            include_snapshot=True,
            target_id=None,
            button_label=cfg.serial_buttons.all_comment,
        )
        _record_serial_event(tag_hex, kind="button_all", granted=res is not None, target_id="all")
        if res is not None:
            signal_doorbell_pressed()
        else:
            signal_doorbell_failed()
        return kind

    if kind == "ring_target" and target is not None:
        logger.info(
            "Serial doorbell button pressed: target='%s' (%s) [code=%s]",
            target.target_id,
            target.comment,
            tag_hex,
        )
        res = client.send_ring(
            include_snapshot=True,
            target_id=target.target_id,
            button_label=target.comment,
        )
        _record_serial_event(
            tag_hex,
            kind="button_target",
            granted=res is not None,
            target_id=target.target_id,
        )
        if res is not None:
            signal_doorbell_pressed()
        else:
            signal_doorbell_failed()
        return kind

    if kind == "rfid":
        if cipher is None:
            logger.error("RFID tag %s scanned, but AES cipher is not loaded!", tag_hex)
            signal_rfid_rejected()
            return kind

        logger.info("RFID card scanned on UART: %s -> verifying with auth_server...", tag_hex)
        set_rfid_waiting_state()
        granted = verify_tag_with_server(tag_hex, cipher)
        _record_serial_event(tag_hex, kind="rfid", granted=granted)

        if granted:
            logger.info("Card %s accepted by auth_server. Opening gate.", tag_hex)
            media_bridge.set_mic_muted(True)
            try:
                signal_rfid_accepted()
            finally:
                media_bridge.set_mic_muted(False)
        else:
            logger.info("Card %s rejected by auth_server.", tag_hex)
            signal_rfid_rejected()
        return kind

    logger.debug("Ignored serial code %s (RFID disabled and code not in serial_buttons).", tag_hex)
    return "ignore"


def run_rfid_reader_loop() -> None:
    """Main background loop reading both intercom button codes and RFID cards from the shared UART port."""
    cfg = config_manager.settings
    has_serial_buttons = cfg.serial_buttons.enabled and bool(
        cfg.serial_buttons.all_code or cfg.serial_buttons.targets
    )
    if not cfg.rfid.enabled and not has_serial_buttons:
        logger.info("Neither RFID nor serial_buttons are active — skipping UART reader thread.")
        return

    cipher: Optional[AESCipher] = None
    loaded_pem_path: Optional[str] = None
    if cfg.rfid.enabled:
        try:
            cipher = AESCipher.from_pem_file(cfg.rfid.aes_key_pem_path)
            loaded_pem_path = cfg.rfid.aes_key_pem_path
        except Exception as err:
            logger.error("Failed to load AES key from PEM file: %s", err)
            if not has_serial_buttons:
                return

    last_tag_hex: Optional[str] = None
    last_tag_time: float = 0.0

    while True:
        rfid_cfg = config_manager.settings.rfid
        try:
            with serial.Serial(
                port=rfid_cfg.serial_port,
                baudrate=rfid_cfg.baudrate,
                timeout=1.0,
            ) as ser:
                logger.info("UART reader (RFID + serial_buttons) ready on %s.", ser.name)

                while True:
                    first_byte = ser.read(1)
                    if not first_byte:
                        continue

                    time.sleep(0.04)
                    raw_data = first_byte + ser.read(ser.in_waiting)
                    tag_hex = extract_tag_from_frame(raw_data)

                    if tag_hex:
                        config_manager.check_and_reload()
                        cur_cfg = config_manager.settings
                        cooldown = (
                            cur_cfg.serial_buttons.cooldown_sec
                            if cur_cfg.serial_buttons.enabled
                            else 2.0
                        )
                        now = time.monotonic()
                        if tag_hex == last_tag_hex and (now - last_tag_time) < cooldown:
                            ser.reset_input_buffer()
                            continue

                        last_tag_hex = tag_hex
                        last_tag_time = now

                        if cur_cfg.rfid.enabled:
                            latest_pem_path = cur_cfg.rfid.aes_key_pem_path
                            if latest_pem_path != loaded_pem_path:
                                cipher = AESCipher.from_pem_file(latest_pem_path)
                                loaded_pem_path = latest_pem_path
                                logger.info("Reloaded AES key from '%s'.", loaded_pem_path)

                        dispatch_serial_code(tag_hex, cipher=cipher, client=central_client)

                    ser.reset_input_buffer()
                    time.sleep(0.25)

        except serial.SerialException as err:
            logger.error("Serial port error (%s): %s. Retrying in 10s...", rfid_cfg.serial_port, err)
            time.sleep(10.0)
        except Exception as err:
            logger.error("Unexpected error in UART reader loop: %s", err)
            time.sleep(5.0)
