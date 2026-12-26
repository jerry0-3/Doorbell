# Doorbell — Embedded Linux Gate Agent & Encrypted RFID Access Server

**Doorbell** is the embedded Linux hardware suite powering physical entry gates in a LAN-only smart video intercom and access control system. It combines two decoupled, production-hardened Python services sharing a common cryptographic & hot-reload configuration library:

1. **`gate_client/`** — Multi-threaded **ARM64 Linux** hardware agent mounted at each gate/wicket. Manages GPIO lines (`libgpiod` v2), USB V4L2 camera snapshots, on-demand **LiveKit WebRTC** duplex video/audio with **PipeWire WebRTC AEC3** echo cancellation, a shared UART port handling both **multi-button intercom codes** and **RFID cards**, an optional mailbox sensor, and a zero-conflict SSH diagnostic CLI (`gate-ctl`).
2. **`auth_server/`** — Lightweight, architecture-independent (**ARMv7 32-bit / ARM64 / x86_64**) RFID authorization server communicating with gates over a custom **AES-256-GCM encrypted TCP protocol** with replay and clock-drift protection.
3. **`common/`** — Shared Pydantic v2 JSON configuration loader (deep-merging `config.default.json` + `config.local.json`) and AES-256-GCM packet framing library.

---

## Architecture Overview

```mermaid
flowchart TB
    subgraph Hardware["Physical Gate Peripherals"]
        BTN["GPIO Pin 13\nGeneral Doorbell Button"]
        UART["Shared UART (/dev/ttyS1)\nMulti-Button Keypad + RFID Reader"]
        CAM["USB Camera (/dev/video0)"]
        AUDIO["ALSA Mic & Speaker\n(PipeWire WebRTC AEC3)"]
        RELAY["GPIO Outputs\nLock Relay • Status LEDs • Buzzer"]
        MB["Optional Mailbox Sensor\nReed Switch + Local LED"]
    end

    subgraph GateAgent["gate_client (ARM64 Linux — systemd)"]
        LOOP["doorbell_loop.py\n60ms Debounce + Latch"]
        SER["rfid_reader.py\nUART Frame Classifier"]
        MEDIA["media_bridge.py\nOn-Demand Snapshot & LiveKit RTC"]
        HW["hardware.py\nlibgpiod v2 + Audio Queue"]
        MBM["mailbox_monitor.py\nDebounced State Reporter"]
        WS["central_client.py\nPersistent WS + HTTP Client"]
        IPC["control_server.py\nUnix Socket (/run/doorbell/gate-ctl.sock)"]
    end

    CLI["gate-ctl CLI\n(Remote SSH Diagnostics)"]
    CENTRAL["DoorbellCentral\n(LAN Coordinator + LiveKit SFU)"]
    AUTH["auth_server\n(AES-256-GCM TCP :5005)"]

    BTN --> LOOP
    UART --> SER
    CAM --> MEDIA
    AUDIO <--> MEDIA
    HW --> RELAY
    MB <--> MBM

    LOOP --> WS
    SER -->|"Button Codes (all / targets)"| WS
    SER -->|"Other 12-HEX Codes (AES-256-GCM)"| AUTH
    MBM --> WS
    WS <-->|"WebSocket Commands & HTTP Ring"| CENTRAL
    MEDIA <-->|"WebRTC (Active Calls Only)"| CENTRAL
    CLI <-->|"Local IPC JSON"| IPC
    IPC --> HW
    IPC --> MEDIA
    IPC --> WS
```

---

## Key Features

### Gate Hardware Agent (`gate_client/`)
- **On-Demand Media & Zero Idle Overhead**: The USB camera and microphone streams are opened *only* when capturing a ring snapshot or participating in an active LiveKit call/preview. While idle, CPU and USB bus utilization stay near zero.
- **Hardware Acoustic Echo Cancellation (PipeWire WebRTC AEC3)**: Includes a turnkey provisioning script (`gate_client/scripts/setup_pipewire_aec.sh`) creating virtual `doorbell_aec_source` and `doorbell_aec_sink` nodes so outdoor speakers do not feed echo back to mobile callers, while `pw-play` mixes local WAV prompts cleanly without locking ALSA.
- **Shared UART Port (Multi-Button Intercom + RFID Passthrough)**:
  - Parses 14-byte UART frames (`STX 0x02` + 12 ASCII HEX characters + `ETX 0x03`).
  - Matches configured `serial_buttons.all_code` (rings all recipients identically to GPIO pin 13) and `serial_buttons.targets` (e.g. `pietro_1`, `pietro_2` → calls `POST /internal/gates/{gate_id}/ring/{target_id}`).
  - Forwards every other 12-HEX code to `auth_server` over AES-256-GCM TCP for RFID keyfob verification.
- **Safe `libgpiod` v2 Control & Hot-Reload**: Validates against GPIO pin collisions at startup via Pydantic v2, automatically reloads `config.local.json` on edit without restarting the daemon, and cleanly releases all kernel lines on `SIGINT`/`SIGTERM`.
- **Mailbox Monitoring**: Debounces reed/optical sensor transitions (`EMPTY ↔ FULL`), drives an optional local indicator LED, and reports state transitions to `DoorbellCentral` to post or auto-clear mobile notifications.

### Encrypted RFID Server (`auth_server/`)
- **Zero-Dependency Portability**: Designed to run smoothly even on constrained 32-bit ARM boards alongside modern ARM64/x86_64 hosts.
- **AES-256-GCM Frame Security**: Each 62-byte TCP packet carries a 12-byte random nonce, 34-byte encrypted payload (`8-HEX seed` + `12-HEX tag/status` + `14-char YYYYMMDDHHMMSS timestamp`), and 16-byte GCM authentication tag. Rejects replayed packets, mismatched seeds, unauthorized source IPs, and clocks drifting beyond `max_time_drift_sec`.
- **Per-Gate Key Isolation & Hot-Reload**: Supports per-gate `.pem` AES keys and live updates to `allowed_tags` in `auth_server/config.local.json`.

---

## Repository Structure

```text
Doorbell/
├── gate_client/
│   ├── main.py                  # Daemon entry point & signal/cleanup coordinator
│   ├── config.py                # Pydantic v2 models + mtime/size hot-reload manager
│   ├── config.default.json      # Safe defaults (override in config.local.json)
│   ├── hardware.py              # libgpiod v2 GPIO driver, LED/buzzer state machine, WAV queue
│   ├── doorbell_loop.py         # Physical button polling (60ms debounce + latch) & status LED
│   ├── central_client.py        # Auto-reconnecting WebSocket client & HTTP ring/mailbox reporter
│   ├── media_bridge.py          # V4L2 JPEG snapshot capture & LiveKit WebRTC audio/video pump
│   ├── rfid_reader.py           # Shared UART reader (multi-button classifier + AES RFID client)
│   ├── mailbox_monitor.py       # Debounced mailbox sensor monitor
│   ├── control_server.py        # Local Unix Domain Socket IPC server for gate-ctl
│   ├── cli.py & gate-ctl        # Remote SSH diagnostics & self-test CLI
│   ├── scripts/
│   │   └── setup_pipewire_aec.sh # Automated PipeWire WebRTC AEC3 setup for ARM64 Linux
│   ├── etc_systemd_system_doorbell.service # systemd unit template
│   ├── tests/                   # Pytest suite (config, serial buttons, IPC, CLI, FSM client)
│   └── README.md                # Detailed gate_client hardware & gate-ctl operator guide
├── auth_server/
│   ├── main.py                  # Multi-threaded AES-256-GCM TCP RFID authorization server
│   ├── config.py                # Hot-reloadable RFID allowlist & per-gate IP config
│   ├── config.default.json      # Default server configuration
│   └── generate_AES_key.txt     # OpenSSL key generation reference
└── common/
    ├── crypto.py                # AES-256-GCM cipher & timestamp/seed frame validator
    └── config_loader.py         # Deep-merge default + local JSON loader for Pydantic models
```

---

## Quick Setup (Gate SBC — ARM64 Linux)

### 1. Install Dependencies & PipeWire AEC
```bash
sudo apt-get update
sudo apt-get install -y python3-venv python3-dev libgpiod-dev
sudo ./gate_client/scripts/setup_pipewire_aec.sh

python3 -m venv venv
./venv/bin/pip install -r gate_client/requirements.txt
chmod +x gate_client/gate-ctl
```

### 2. Configure `gate_client/config.local.json`
Create `gate_client/config.local.json` (git-ignored) containing only the overrides specific to this gate unit:
```json
{
  "central": {
    "gate_id": "przod",
    "base_url": "http://10.47.34.48:8000",
    "shared_secret": "PASTE_SECRET_GENERATED_IN_ADMIN_PANEL"
  },
  "serial_buttons": {
    "enabled": true,
    "all_code": "000000000000",
    "all_comment": "Wszyscy (przycisk ogólny)",
    "targets": [
      { "code": "000000000001", "target_id": "pietro_1", "comment": "Pierwsze piętro" },
      { "code": "000000000002", "target_id": "pietro_2", "comment": "Drugie piętro" }
    ]
  },
  "mailbox": {
    "enabled": true
  }
}
```

### 3. Enable `systemd` Service
```bash
sudo cp gate_client/etc_systemd_system_doorbell.service /etc/systemd/system/doorbell.service
sudo systemctl daemon-reload
sudo systemctl enable --now doorbell.service
```

---

## Remote SSH Testing & Hardware Diagnostics (`gate-ctl`)

Every physical, audio, camera, UART, and network function of a gate unit can be verified remotely over SSH using **`./gate_client/gate-ctl`**.

### Zero-Conflict Dual-Mode Execution
- **Live Daemon Mode (default)**: `gate-ctl` sends JSON commands over the local Unix Domain Socket (`/run/doorbell/gate-ctl.sock`) directly into the running `doorbell.service` daemon. This completely eliminates `Device or resource busy` errors on `libgpiod`, `/dev/ttyS1`, and `/dev/video0`.
- **Standalone Mode (`--standalone`)**: Runs tests directly against hardware when `doorbell.service` is stopped (ideal during initial board bring-up or pin debugging).

### Complete `gate-ctl` Command Reference

| Command | Purpose |
| :--- | :--- |
| `./gate_client/gate-ctl doctor` | Full health audit: config & secret validation, daemon WebSocket status, GPIO chip, USB camera & OpenCV, PipeWire/ALSA player & LiveKit SDK, UART + AES key + `auth_server` TCP reachability, and authenticated HTTP ping to `DoorbellCentral`. |
| `./gate_client/gate-ctl status` | Dumps live daemon JSON telemetry: uptime, WebSocket connection state, active WebRTC call & published video frames, physical button state, LED mode, mailbox sensor/confirmed state, configured `serial_buttons`, and recent UART events. |
| `./gate_client/gate-ctl test unlock [--duration 3]` | Energizes the gate lock relay, confirmation LEDs, and plays `gate_open` WAV. |
| `./gate_client/gate-ctl test leds --mode <mode> [--duration 3]` | Exercises status LED patterns: `normal`, `waiting`, `rfid-ok`, `rfid-fail`. |
| `./gate_client/gate-ctl test buzzer --count 3` | Triggers test beep sequence on the GPIO buzzer. |
| `./gate_client/gate-ctl test button --timeout 15` | Streams real-time physical doorbell button press/release events to the SSH console. |
| `./gate_client/gate-ctl test audio <sound>` | Plays a configured WAV (`confirm`, `reject`, `gate_open`, `doorbell`, `transfer`) through the PipeWire/ALSA queue. |
| `./gate_client/gate-ctl test audio-loopback --seconds 4` | Records from the configured AEC microphone (`doorbell_aec_source`), prints peak PCM16 amplitude, and plays back through `doorbell_aec_sink`. |
| `./gate_client/gate-ctl test snapshot --out /tmp/snap.jpg` | Captures a live USB camera JPEG snapshot and prints capture latency and byte size. |
| `./gate_client/gate-ctl test ring [--target pietro_1] [--no-snapshot]` | Simulates a real doorbell ring (general or targeted apartment button) with camera snapshot sent to `DoorbellCentral`. |
| `./gate_client/gate-ctl test webrtc --seconds 10` | Requests a diagnostic LiveKit token from `DoorbellCentral`, connects to room `diag_<gate_id>`, streams live camera + microphone for N seconds, and reports total published video frames. |
| `./gate_client/gate-ctl test mailbox <sub_action>` | Tests mailbox subsystem: `read` (live GPIO sensor), `led-on` / `led-off` (local indicator LED), `sim-full` / `sim-empty` (sends real mailbox notifications/clear events to `DoorbellCentral` & phones). |
| `./gate_client/gate-ctl test rfid-verify <12_HEX>` | Executes a real AES-256-GCM encrypted TCP query against `auth_server` and prints `granted: true/false`. |
| `./gate_client/gate-ctl test rfid-listen --timeout 20` | Watches live UART card/button reads in real time (use `--standalone` with service stopped to inspect raw hex bytes). |

> For detailed hardware wiring tables, PipeWire AEC troubleshooting, and step-by-step commissioning checklists, see [gate_client/README.md](gate_client/README.md).
