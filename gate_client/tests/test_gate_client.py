"""Automated unit & integration tests for the overhauled `gate_client` and `gate-ctl` CLI."""

from datetime import datetime
import json
from pathlib import Path
import socketserver
import threading
import time
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from central_client import CentralClient
from cli import main as cli_main
from common.crypto import ACCESS_GRANTED_CODE, AESCipher, parse_and_validate_frame
from config import CentralServerConfig, GateAppConfig, HotReloadGateConfigManager
from control_server import LocalControlServer, send_control_request
import doorbell_loop
import hardware
import mailbox_monitor
from rfid_reader import (
    classify_serial_code,
    dispatch_serial_code,
    extract_tag_from_frame,
    verify_tag_with_server,
)


def test_central_ws_url_derivation_and_gpio_collision_validation(tmp_path: Path):
    c1 = CentralServerConfig(gate_id="tyl", base_url="http://10.47.34.46:8000/")
    assert c1.effective_ws_url == "ws://10.47.34.46:8000/internal/gates/tyl/ws"

    c2 = CentralServerConfig(gate_id="przod", base_url="https://central.lan")
    assert c2.effective_ws_url == "wss://central.lan/internal/gates/przod/ws"

    default_cfg = json.loads(
        (Path(__file__).resolve().parent.parent / "config.default.json").read_text(encoding="utf-8")
    )
    # Ignorowanie starych pól z poprzedniej wersji przy aktualizacji config.local.json
    default_cfg["legacy_unused_field"] = 123
    parsed = GateAppConfig.model_validate(default_cfg)
    assert parsed.central.gate_id == default_cfg["central"]["gate_id"]

    # Kolizja linii GPIO musi rzucić błąd walidacji
    default_cfg["gpio"]["gate"]["line"] = default_cfg["gpio"]["button"]["line"]
    with pytest.raises(ValidationError):
        GateAppConfig.model_validate(default_cfg)

    # Test hot-reloadu z plikiem lokalnym
    def_file = tmp_path / "default.json"
    loc_file = tmp_path / "local.json"
    clean_cfg = json.loads(
        (Path(__file__).resolve().parent.parent / "config.default.json").read_text(encoding="utf-8")
    )
    def_file.write_text(json.dumps(clean_cfg), encoding="utf-8")
    loc_file.write_text(json.dumps({"central": {"gate_id": "przod"}}), encoding="utf-8")

    mgr = HotReloadGateConfigManager(
        check_interval_sec=0.0, default_path=def_file, local_path=loc_file
    )
    assert mgr.settings.central.gate_id == "przod"

    time.sleep(0.02)
    loc_file.write_text(json.dumps({"central": {"gate_id": "tyl_biuro"}}), encoding="utf-8")
    assert mgr.check_and_reload(force=True) is True
    assert mgr.settings.central.gate_id == "tyl_biuro"


def test_central_client_command_dispatch_and_ring_with_snapshot():
    client = CentralClient(snapshot_provider=lambda: b"\xff\xd8JPEGDATA")

    with (
        patch("central_client.open_gate") as mock_open,
        patch("central_client.cancel_doorbell_waiting") as mock_cancel,
        patch("central_client.media_bridge.join_call") as mock_join,
        patch("central_client.media_bridge.leave_call") as mock_leave,
        patch("central_client.play_named_sound") as mock_play,
    ):
        client.handle_command({"cmd": "unlock"})
        mock_open.assert_called_once()
        mock_cancel.assert_called()

        client.handle_command(
            {
                "cmd": "join_call",
                "call_id": "c-123",
                "livekit_url": "ws://10.47.34.46:7880",
                "livekit_token": "jwt_tok",
                "room_name": "call_przod_c123",
            }
        )
        mock_join.assert_called_once_with(
            call_id="c-123",
            livekit_url="ws://10.47.34.46:7880",
            livekit_token="jwt_tok",
            room_name="call_przod_c123",
        )

        client.handle_command({"cmd": "play_audio", "sound": "transfer"})
        mock_play.assert_called_once_with("transfer")

        client.handle_command({"cmd": "leave_call", "call_id": "c-123"})
        mock_leave.assert_called_once_with(call_id="c-123")

    with patch("central_client.requests.post") as mock_post:
        fake_resp = MagicMock()
        fake_resp.raise_for_status.return_value = None
        fake_resp.json.return_value = {"call_id": "abc-1", "state": "RINGING"}
        mock_post.return_value = fake_resp

        res = client.send_ring(include_snapshot=True)
        assert res is not None and res["call_id"] == "abc-1"
        _, kwargs = mock_post.call_args
        assert "X-Gate-Secret" in kwargs["headers"]
        assert "snapshot" in kwargs["files"]
        assert kwargs["files"]["snapshot"][1] == b"\xff\xd8JPEGDATA"


def test_doorbell_button_loop_debounces_and_latches():
    states = iter(["0", "1", "1", "1", "1", "0", "0", "1", "1"])
    stop_ev = threading.Event()

    def fake_read() -> str:
        try:
            return next(states)
        except StopIteration:
            stop_ev.set()
            return "0"

    fake_client = MagicMock(spec=CentralClient)
    fake_client.send_ring.return_value = {"call_id": "c1"}

    with (
        patch.object(doorbell_loop, "read_button_state", side_effect=fake_read),
        patch.object(doorbell_loop, "signal_doorbell_pressed") as mock_pressed,
        patch.object(doorbell_loop, "update_status_led"),
    ):
        doorbell_loop.run_doorbell_controller(client=fake_client, stop_event=stop_ev)

    # Dwa osobne przytrzymania przycisku przedzielone zwolnieniem -> dokładnie 2 wywołania send_ring
    assert fake_client.send_ring.call_count == 2
    assert mock_pressed.call_count == 2


def test_mailbox_monitor_reports_both_full_and_empty_transitions():
    reported: List[bool] = []
    stop_ev = threading.Event()
    readings = [False, True, True, True, False, False, False]
    idx = {"i": 0}

    def fake_sensor() -> bool:
        i = idx["i"]
        if i < len(readings):
            val = readings[i]
            idx["i"] += 1
            return val
        stop_ev.set()
        return False

    orig_enabled = hardware.config_manager.settings.mailbox.enabled
    orig_debounce = hardware.config_manager.settings.mailbox.debounce_sec
    hardware.config_manager.settings.mailbox.enabled = True
    hardware.config_manager.settings.mailbox.debounce_sec = 0.05

    try:
        with (
            patch.object(mailbox_monitor, "read_mailbox_sensor", side_effect=fake_sensor),
            patch.object(mailbox_monitor, "set_mailbox_led") as mock_led,
        ):
            mailbox_monitor.run_mailbox_monitor_loop(
                on_state_change=lambda state: (reported.append(state) or True),
                stop_event=stop_ev,
                poll_interval=0.03,
            )

        # Stan początkowy (False) -> wykryto pocztę (True) -> wyjęto pocztę (False)
        assert reported == [False, True, False]
        assert mock_led.call_count >= 3
    finally:
        hardware.config_manager.settings.mailbox.enabled = orig_enabled
        hardware.config_manager.settings.mailbox.debounce_sec = orig_debounce


def test_rfid_uart_frame_parser_and_aes_server_roundtrip(tmp_path: Path):
    good_frame = b"\x00\x0200001234abcd\x03\xff"
    assert extract_tag_from_frame(good_frame) == "00001234ABCD"
    assert extract_tag_from_frame(b"\x02ZZZZZZZZZZZZ\x03") is None
    assert extract_tag_from_frame(b"short") is None

    # Test pełnej szyfrowanej wymiany AES-256-GCM z lokalnym gniazdem TCP (jak auth_server)
    import base64 as b64
    import os

    raw_key = os.urandom(32)
    pem_file = tmp_path / "test_key.pem"
    pem_file.write_text(
        "-----BEGIN AES KEY-----\n"
        + b64.b64encode(raw_key).decode("ascii")
        + "\n-----END AES KEY-----\n",
        encoding="utf-8",
    )
    cipher = AESCipher.from_pem_file(str(pem_file))

    class FakeAuthHandler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            pkt = self.request.recv(1024)
            dec = cipher.decrypt_payload(pkt)
            assert dec is not None
            parsed = parse_and_validate_frame(dec, max_time_drift_sec=10.0)
            assert parsed is not None
            seed_hex, tag_hex = parsed
            verdict = ACCESS_GRANTED_CODE if tag_hex == "00001234ABCD" else "DENIED000000"
            now_s = datetime.now().strftime("%Y%m%d%H%M%S")
            self.request.sendall(cipher.encrypt_payload(f"{seed_hex}{verdict}{now_s}"))

    srv = socketserver.TCPServer(("127.0.0.1", 0), FakeAuthHandler)
    _, port = srv.server_address
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    orig_ip = hardware.config_manager.settings.rfid.auth_server_ip
    orig_port = hardware.config_manager.settings.rfid.auth_server_port
    hardware.config_manager.settings.rfid.auth_server_ip = "127.0.0.1"
    hardware.config_manager.settings.rfid.auth_server_port = port
    try:
        assert verify_tag_with_server("00001234ABCD", cipher) is True
        assert verify_tag_with_server("999999999999", cipher) is False
    finally:
        hardware.config_manager.settings.rfid.auth_server_ip = orig_ip
        hardware.config_manager.settings.rfid.auth_server_port = orig_port
        srv.shutdown()
        srv.server_close()


def test_local_control_server_and_gate_ctl_cli_commands(tmp_path: Path, capsys):
    fake_client = MagicMock(spec=CentralClient)
    fake_client.get_status.return_value = {
        "gate_id": "przod",
        "central_base_url": "http://10.47.34.46:8000",
        "ws_connected": True,
    }
    fake_client.send_ring.return_value = {"call_id": "cli-ring-1", "state": "RINGING"}
    fake_client.report_mailbox_state.return_value = True

    srv = LocalControlServer(endpoint="tcp://127.0.0.1:0", client=fake_client)
    assert srv.start_background() is True
    ep = srv.bound_endpoint

    try:
        st = send_control_request({"action": "status"}, endpoint=ep)
        assert st is not None and st["ok"] is True
        assert st["central"]["ws_connected"] is True

        with (
            patch("control_server.open_gate") as mock_open,
            patch("control_server.media_bridge.capture_snapshot_jpeg", return_value=b"\xff\xd8SNAP"),
        ):
            rc_unlock = cli_main(["--socket", ep, "test", "unlock", "--duration", "1.5"])
            assert rc_unlock == 0
            mock_open.assert_called_once_with(duration_override=1.5)

            snap_out = tmp_path / "out.jpg"
            rc_snap = cli_main(["--socket", ep, "test", "snapshot", "--out", str(snap_out)])
            assert rc_snap == 0
            assert snap_out.read_bytes() == b"\xff\xd8SNAP"

            rc_ring = cli_main(["--socket", ep, "test", "ring"])
            assert rc_ring == 0
            fake_client.send_ring.assert_called_once_with(
                include_snapshot=True, target_id=None, button_label=None
            )

            fake_client.send_ring.reset_mock()
            rc_ring_target = cli_main(
                ["--socket", ep, "test", "ring", "--target", "pietro_1", "--label", "Pierwsze piętro"]
            )
            assert rc_ring_target == 0
            fake_client.send_ring.assert_called_once_with(
                include_snapshot=True, target_id="pietro_1", button_label="Pierwsze piętro"
            )

            rc_mb = cli_main(["--socket", ep, "test", "mailbox", "sim-full"])
            assert rc_mb == 0
            fake_client.report_mailbox_state.assert_called_once_with(True)
    finally:
        srv.stop()
    _ = capsys.readouterr()


def test_serial_buttons_classification_dispatch_and_rfid_passthrough():
    raw_cfg = json.loads(
        (Path(__file__).resolve().parent.parent / "config.default.json").read_text(encoding="utf-8")
    )
    raw_cfg["serial_buttons"] = {
        "enabled": True,
        "cooldown_sec": 2.0,
        "all_code": "000000000010",
        "all_comment": "Wszyscy domownicy",
        "targets": [
            {"code": "000000000011", "target_id": "pietro_1", "comment": "Pierwsze piętro"},
            {"code": "12 - Drugie piętro", "target_id": "pietro_2", "comment": ""},
        ],
    }
    cfg = GateAppConfig.model_validate(raw_cfg)
    assert cfg.serial_buttons.targets[1].code == "000000000012"
    assert cfg.serial_buttons.targets[1].comment == "Drugie piętro"

    # Kolizja kodu między all_code a targets musi zostać odrzucona przez walidator
    dup_cfg = json.loads(json.dumps(raw_cfg))
    dup_cfg["serial_buttons"]["targets"].append(
        {"code": "000000000010", "target_id": "kolizja", "comment": "Duplikat"}
    )
    with pytest.raises(ValidationError):
        GateAppConfig.model_validate(dup_cfg)

    assert classify_serial_code("000000000010", cfg) == ("ring_all", None)
    kind_t1, t1 = classify_serial_code("000000000011", cfg)
    assert kind_t1 == "ring_target" and t1 is not None and t1.target_id == "pietro_1"
    # Każdy inny kod z tego samego portu szeregowego trafia do auth_server jako karta RFID!
    assert classify_serial_code("ABCDEF123456", cfg) == ("rfid", None)

    fake_client = MagicMock(spec=CentralClient)
    fake_client.send_ring.return_value = {"call_id": "c-btn"}
    fake_cipher = MagicMock(spec=AESCipher)

    orig_sb = hardware.config_manager.settings.serial_buttons
    hardware.config_manager.settings.serial_buttons = cfg.serial_buttons
    try:
        with (
            patch("rfid_reader.signal_doorbell_pressed") as mock_bell_ok,
            patch("rfid_reader.verify_tag_with_server", return_value=True) as mock_rfid_srv,
            patch("rfid_reader.signal_rfid_accepted") as mock_rfid_ok,
            patch("rfid_reader.set_rfid_waiting_state"),
        ):
            # 1. Kod ogólny -> dzwoni do wszystkich, NIE odpytuje auth_server
            assert dispatch_serial_code("000000000010", cipher=fake_cipher, client=fake_client) == "ring_all"
            fake_client.send_ring.assert_called_with(
                include_snapshot=True, target_id=None, button_label="Wszyscy domownicy"
            )
            mock_rfid_srv.assert_not_called()

            # 2. Kod piętra -> dzwoni na endpoint /ring/pietro_1, NIE odpytuje auth_server
            assert dispatch_serial_code("000000000011", cipher=fake_cipher, client=fake_client) == "ring_target"
            fake_client.send_ring.assert_called_with(
                include_snapshot=True, target_id="pietro_1", button_label="Pierwsze piętro"
            )
            mock_rfid_srv.assert_not_called()
            assert mock_bell_ok.call_count == 2

            # 3. Nieznany kod (karta RFID) -> trafia do auth_server dokładnie jak dotychczas!
            assert dispatch_serial_code("ABCDEF123456", cipher=fake_cipher, client=fake_client) == "rfid"
            mock_rfid_srv.assert_called_once_with("ABCDEF123456", fake_cipher)
            mock_rfid_ok.assert_called_once()
    finally:
        hardware.config_manager.settings.serial_buttons = orig_sb


def test_media_bridge_disables_simulcast_and_auto_leaves_empty_room() -> None:
    import asyncio
    import types
    import media_bridge as mb_mod

    published_opts = []
    disconnected = {"flag": False}

    class _FakeLocalParticipant:
        async def publish_track(self, _track, opts):
            published_opts.append(opts)

    class _FakeRoom:
        def __init__(self):
            self.remote_participants = {}
            self.local_participant = _FakeLocalParticipant()

        def on(self, _event_name):
            def _dec(fn):
                return fn

            return _dec

        async def connect(self, _url, _token):
            return None

        async def disconnect(self):
            disconnected["flag"] = True

    class _FakeTrackPublishOptions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class _FakeVideoEncoding:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_rtc = types.SimpleNamespace(
        Room=_FakeRoom,
        VideoSource=lambda w, h: ("vs", w, h),
        LocalVideoTrack=types.SimpleNamespace(create_video_track=lambda name, src: (name, src)),
        TrackSource=types.SimpleNamespace(SOURCE_CAMERA="cam", SOURCE_MICROPHONE="mic"),
        TrackPublishOptions=_FakeTrackPublishOptions,
        VideoEncoding=_FakeVideoEncoding,
        TrackKind=types.SimpleNamespace(KIND_AUDIO="audio"),
    )

    bridge = mb_mod.GateMediaBridge()
    orig_media = mb_mod.config_manager.settings.media
    mb_mod.config_manager.settings.media = orig_media.model_copy(
        update={
            "camera_enabled": True,
            "audio_enabled": False,
            "empty_room_timeout_sec": 5.0,
            "max_call_duration_sec": 60.0,
        }
    )

    # Przyspieszamy test nadpisując asyncio.sleep w module tylko dla pętli strażnika
    orig_sleep = asyncio.sleep
    async def _fast_sleep(_sec):
        await orig_sleep(0.01)

    orig_monotonic = mb_mod.time.monotonic
    fake_clock = {"t": 100.0}
    def _advancing_monotonic():
        fake_clock["t"] += 2.0
        return fake_clock["t"]

    async def _fake_pump(_vs, ev):
        await ev.wait()

    try:
        with (
            patch.object(mb_mod, "rtc", fake_rtc),
            patch.object(mb_mod, "cv2", object()),
            patch.object(mb_mod, "np", object()),
            patch.object(bridge, "_pump_usb_camera", side_effect=_fake_pump),
            patch.object(mb_mod.asyncio, "sleep", side_effect=_fast_sleep),
            patch.object(mb_mod.time, "monotonic", side_effect=_advancing_monotonic),
        ):
            asyncio.run(
                bridge._run_livekit_session(
                    call_id="c-empty-guard",
                    livekit_url="ws://127.0.0.1:7880",
                    livekit_token="tok",
                    room_name="call_front_test",
                    stop_event=asyncio.Event(),
                )
            )
    finally:
        mb_mod.config_manager.settings.media = orig_media

    assert disconnected["flag"] is True
    assert len(published_opts) == 1
    assert published_opts[0].kwargs["simulcast"] is False
    assert published_opts[0].kwargs["video_encoding"].kwargs["max_bitrate"] == 450_000
