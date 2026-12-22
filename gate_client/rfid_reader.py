"""
UART RFID card reader + encrypted TCP AES-256-GCM verification with `auth_server`.
Note: `auth_server` protocol remains 100% unchanged for compatibility with the 32-bit ARM host.
"""

from collections import deque
from datetime import datetime
import logging
import secrets
import socket
import threading
import time
from typing import Any, Deque, Dict, List, Optional

import serial

from common.crypto import (
    ACCESS_GRANTED_CODE,
    AESCipher,
    ENCRYPTED_PACKET_SIZE,
    parse_and_validate_frame,
)
from config import config_manager
from hardware import (
    set_rfid_waiting_state,
    signal_rfid_accepted,
    signal_rfid_rejected,
)
from media_bridge import media_bridge

logger = logging.getLogger("vbram_log")

STX_BYTE = 0x02
ETX_BYTE = 0x03
RFID_FRAME_LENGTH = 14

_recent_reads_lock = threading.Lock()
_recent_reads: Deque[Dict[str, Any]] = deque(maxlen=25)


def get_recent_rfid_reads() -> List[Dict[str, Any]]:
    with _recent_reads_lock:
        return list(_recent_reads)


def _record_rfid_event(tag_hex: str, granted: bool) -> None:
    with _recent_reads_lock:
        _recent_reads.append(
            {
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "tag_hex": tag_hex,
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


def run_rfid_reader_loop() -> None:
    """Main background loop reading RFID cards from UART."""
    rfid_cfg = config_manager.settings.rfid
    if not rfid_cfg.enabled:
        logger.info("RFID reader module is disabled in configuration.")
        return

    try:
        cipher = AESCipher.from_pem_file(rfid_cfg.aes_key_pem_path)
    except Exception as err:
        logger.error("Failed to load AES key from PEM file: %s", err)
        return

    last_tag_hex: Optional[str] = None
    last_tag_time: float = 0.0
    loaded_pem_path = rfid_cfg.aes_key_pem_path

    while True:
        try:
            with serial.Serial(
                port=rfid_cfg.serial_port,
                baudrate=rfid_cfg.baudrate,
                timeout=1.0,
            ) as ser:
                logger.info("RFID reader ready on port %s.", ser.name)

                while True:
                    first_byte = ser.read(1)
                    if not first_byte:
                        continue

                    time.sleep(0.04)
                    raw_data = first_byte + ser.read(ser.in_waiting)
                    tag_hex = extract_tag_from_frame(raw_data)

                    if tag_hex:
                        now = time.monotonic()
                        if tag_hex == last_tag_hex and (now - last_tag_time) < 2.0:
                            ser.reset_input_buffer()
                            continue

                        last_tag_hex = tag_hex
                        last_tag_time = now
                        logger.info("RFID tag scanned: %s", tag_hex)

                        latest_pem_path = config_manager.settings.rfid.aes_key_pem_path
                        if latest_pem_path != loaded_pem_path:
                            cipher = AESCipher.from_pem_file(latest_pem_path)
                            loaded_pem_path = latest_pem_path
                            logger.info("Reloaded AES key from '%s'.", loaded_pem_path)

                        set_rfid_waiting_state()

                        granted = verify_tag_with_server(tag_hex, cipher)
                        _record_rfid_event(tag_hex, granted)

                        if granted:
                            logger.info("Card %s accepted. Opening gate.", tag_hex)
                            media_bridge.set_mic_muted(True)
                            try:
                                signal_rfid_accepted()
                            finally:
                                media_bridge.set_mic_muted(False)
                        else:
                            logger.info("Card %s rejected.", tag_hex)
                            signal_rfid_rejected()

                    ser.reset_input_buffer()
                    time.sleep(0.3)

        except serial.SerialException as err:
            logger.error("Serial port error (%s): %s. Retrying in 10s...", rfid_cfg.serial_port, err)
            time.sleep(10.0)
        except Exception as err:
            logger.error("Unexpected error in RFID loop: %s", err)
            time.sleep(5.0)
